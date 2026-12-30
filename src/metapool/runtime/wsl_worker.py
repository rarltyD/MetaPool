"""Pinned native Linux worker. JSON control messages never contain commands.

Only this process owns Linux jobs/locks. The Windows client imports original
inputs and publishes verified exports; it never reads Linux PID ownership.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import queue
import re
import secrets
import shutil
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import uuid

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from metapool.core.models import KaijuProfile
from metapool.kaiju_pins import COMMIT, INDEX_FORMAT, VERSION as KAIJU_VERSION
from metapool.database.catalog import DatabaseCatalog
from metapool.database.manager import build_database
from metapool.engines.kaiju.adapter import (GREEDY_FRONTIER_BUILDS, LISTING_PATCHSETS, SESSION_READY_LINES, KaijuAdapter,
                                            greedy_frontier_patchset)
from metapool.engines.kaiju.registry import (EngineRegistry, contained_path, default_hash_store, sha256_file,
                                             use_hash_store)
from metapool.runtime.jobs import MAX_BATCH_SAMPLES, JobController, JobError, JobSpec
from metapool.results.kaiju_outputs import PinnedPackage, Postprocess, PostprocessError
from metapool.platform import native
from metapool.platform.process import ProcessCancelled, more_open_files
from metapool.runtime.store import atomic_json, imports_lock, utc_now

PROTOCOL = 1
# One control frame (64 KiB do not hold a paired batch's receipts).
MAX_MESSAGE_BYTES = 1024 * 1024
MAX_HISTORY_BODY_BYTES = 56 * 1024     # a page of the history or of the catalogue
# one database may fill a page by itself. The page bound is as old as the 64-KiB frame; a database of some
# 200 parts with the receipts of its nr volumes is larger, and the refusal hid every database of the runtime.
MAX_DATABASE_BODY_BYTES = 512 * 1024
MAX_SESSION_REQUESTS = 65536
MAX_SURVEY_BYTES = 512 * 1024      # the survey of «Debug…», well inside MAX_MESSAGE_BYTES
REQUIRED_RESULTS = {"classification.tsv", "reads.jsonl", "summary.json", "report/results.sqlite",
                    "report/summary.json", "report/report.html", "report/objects.tsv",
                    "report/objects.csv", "report/taxa.tsv"}
# the window's copy of a finished analysis is not started when it would leave its drive
# below the floor (gui/i18n.py RUNTIME). On the drive of the Linux disk a full drive would stop
# ext4.vhdx from growing and turn Linux read-only (platform/disk.py).
# Samples one analysis in turns may take — as many as the window's samples table holds (the
# whole analysis is one JobSpec there); each turn is a batch of up to MAX_BATCH_SAMPLES too
MAX_TURN_SAMPLES = MAX_BATCH_SAMPLES
EXPORT_SPACE_MESSAGE = ("The results of this analysis take {size} GiB, and drive {drive}, where the window keeps its "
                        "copy of them, has {free} GiB free; MetaPool keeps {floor} GiB free there. The analysis is "
                        "complete and its results stay in Linux: free space on that drive, then select the analysis "
                        "in Jobs and press “Resume” or “Show result” to copy them.")
# what a file takes on the drive beyond its bytes (its last block, its directory entry), and the receipt
EXPORT_FILE_OVERHEAD = 4096
EXPORT_RECEIPT_RESERVE = 1024 * 1024
# an analysis in turns deletes a finished turn from Linux once the window's copy is verified
RELEASED_MESSAGE = ("The results of this analysis were deleted from Linux after the window's copy of them had been "
                    "verified: an analysis in turns frees the disk for its next turn. They cannot be fetched from "
                    "Linux again; the window's copy holds them, and so does the folder they were saved to, if one "
                    "was chosen.")
RELEASE_RECORD = "release.json"
REQUEST_KEY = r"[0-9a-f]{32}"


class WorkerError(ValueError):
    pass


def validate_linux_user(username: str) -> str:
    if not isinstance(username, str) or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", username):
        raise WorkerError("Invalid Linux username")
    return username


def linux_identity() -> dict:
    """Read the running account from passwd, never from inherited HOME/USER."""
    if sys.platform != "linux":
        raise WorkerError("Linux execution identity is available only inside Linux")
    import pwd
    uid = os.getuid()
    if os.geteuid() != uid:
        raise WorkerError("Worker real and effective Linux UID differ")
    account = pwd.getpwuid(uid)
    username = validate_linux_user(account.pw_name)
    home = "/root" if username == "root" else "/home/" + username
    if (account.pw_uid != uid or account.pw_dir != home
            or (uid == 0) != (username == "root")):
        raise WorkerError("Worker requires the selected normal account and its own Linux home")
    return {"username": username, "uid": uid, "home": home}


def live_identity(data: dict) -> dict:
    """The account this process runs as, in the form the worker manifest `data` pins it."""
    if not native.is_native(data.get("distribution")):
        return linux_identity()
    try:
        return native.account(data["identity"]["home"])
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise WorkerError(str(error)) from error


def validate_runtime_location(value: str, identity: dict) -> Path:
    """New versions live directly under the selected account's native home."""
    if not isinstance(value, str) or any(char in value for char in "\0\r\n"):
        raise WorkerError("Invalid worker version path")
    path = PurePosixPath(value)
    if (not path.is_absolute() or path.as_posix() != value or ".." in path.parts
            or path.parent.as_posix() != identity["home"]
            or not re.fullmatch(r"metapool-wsl-runtime-[A-Za-z0-9][A-Za-z0-9_.-]*", path.name)):
        raise WorkerError("Use a new metapool-wsl-runtime-* directory inside the selected Linux home")
    return Path(value)


def reject_path_symlinks(path: Path) -> None:
    """Refuse every existing ancestor, including a symlinked home or root."""
    for candidate in (path, *path.parents):
        if candidate.is_symlink():
            raise WorkerError("Worker installation path contains a symbolic link: " + str(candidate))


def mapped_local_directory(value: str) -> Path:
    if (not isinstance(value, str) or not 1 <= len(value) <= 4096
            or any(char in value for char in "\0\r\n") or not re.match(r"^/mnt/[a-z]/", value)):
        raise WorkerError("Export requires a mapped local Windows drive directory")
    path = PurePosixPath(value)
    if path.as_posix() != value or ".." in path.parts:
        raise WorkerError("Export directory must be canonical without traversal")
    return Path(value)


def local_directory(value: str) -> Path:
    """The window's folder when the worker is on the same Linux (platform/native.py): any canonical path."""
    try:
        return Path(native.local_path(value))
    except ValueError as error:
        raise WorkerError(str(error)) from error


def local_source_path(value: str) -> Path:
    """An input file on the same Linux. The window sends the file a link leads to, so a link here is
    another file than the one that was chosen and hashed."""
    path = local_directory(value)
    if path.resolve(strict=True) != path or not path.is_file():
        raise WorkerError("Input is not a regular file at this path")
    return path


def export_cache_marker(arguments: dict) -> bytes:
    fields = ("nonce", "channel_nonce", "runtime_id", "runtime_fingerprint", "worker_manifest_sha256", "linux_root", "cache_root")
    payload = dict(schema_version=1, **{name: arguments[name] for name in fields})
    return (json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def _pinned_part(system: dict, *, on_this_linux: bool = False) -> dict:
    """The pinned environment without the kernel release, which WSL updates on its own; on the computer's
    own Linux also without /etc/os-release, which the system's ordinary updates change. The runtime brings
    its own Python, loader and libraries, so neither changes what an analysis runs with."""
    changing = {"kernel", "os_release_sha256"} if on_this_linux else {"kernel"}
    return {key: value for key, value in system.items() if key not in changing}


def system_fingerprint() -> dict:
    executable = Path(sys.executable).resolve()
    release = Path("/etc/os-release")
    return {"python_path": str(executable), "python_sha256": sha256_file(executable),
            "python_version": sys.version, "os": sys.platform,
            "kernel": platform.release(), "architecture": platform.machine(),
            "byte_order": sys.byteorder, "long_bytes": struct.calcsize("l"),
            "sqlite_version": sqlite3.sqlite_version,
            "uid": os.getuid() if hasattr(os, "getuid") else None,
            "os_release_sha256": sha256_file(release) if release.is_file() else None}


def canonical_hash(value: dict) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def _identifier(value, label="identifier") -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", value):
        raise WorkerError(f"Invalid {label}")
    return value


def _fields(value, required, optional=()):
    if not isinstance(value, dict) or not set(required).issubset(value) or set(value) - set(required) - set(optional):
        raise WorkerError("Missing or unsupported request fields")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise WorkerError("Duplicate JSON field")
        result[key] = value
    return result


def decode_request(line: bytes) -> dict:
    if len(line) > MAX_MESSAGE_BYTES or not line.endswith(b"\n"):
        raise WorkerError("Control message must be a complete JSON line of at most 1 MiB")
    def invalid_constant(value):
        raise WorkerError("Non-finite JSON number")
    try:
        value = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_object,
                           parse_constant=invalid_constant)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise WorkerError("Invalid UTF-8 JSON control message") from error
    _fields(value, {"protocol", "id", "operation", "arguments"})
    if isinstance(value["protocol"], bool) or value["protocol"] != PROTOCOL:
        raise WorkerError("Unsupported worker protocol")
    _identifier(value["id"], "request id")
    _identifier(value["operation"], "operation")
    if not isinstance(value["arguments"], dict):
        raise WorkerError("Arguments must be an object")
    return value


def encode_message(message: dict) -> bytes:
    try:
        raw = (json.dumps(message, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    except (ValueError, TypeError, RecursionError) as error:
        raise WorkerError("Response is not finite JSON") from error
    if len(raw) > MAX_MESSAGE_BYTES:
        raise WorkerError("Response exceeds 1 MiB; use bounded catalogue/history requests")
    return raw


def validate_source_path(value: str) -> Path:
    # WSL local-drive mapping only. Never reinterpret command text, UNC paths
    # or Linux native private files as Windows-selected input.
    if (not isinstance(value, str) or len(value) > 4096 or
            not re.match(r"^/mnt/[a-z]/", value) or any(c in value for c in "\0\r\n")):
        raise WorkerError("Input requires a mapped local Windows drive path")
    path = Path(value)
    if ".." in path.parts or path.is_symlink():
        raise WorkerError("Input path contains traversal or a symbolic link")
    resolved = path.resolve(strict=True)
    if not re.match(r"^/mnt/[a-z]/", str(resolved)) or not resolved.is_file():
        raise WorkerError("Input is not a regular local-drive file")
    return resolved


def hash_pinned_file(path: Path, check_cancelled=None) -> str:
    if check_cancelled is None:
        return sha256_file(path)
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            check_cancelled()
            digest.update(block)
    check_cancelled()
    return digest.hexdigest()


def copy_pinned(source: Path, destination: Path, expected_sha256: str, expected_size: int,
                *, check_cancelled=None) -> None:
    check = check_cancelled or (lambda: None)
    check()
    if (not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)
            or isinstance(expected_size, bool) or not isinstance(expected_size, int) or expected_size < 0):
        raise WorkerError("Input pin requires SHA-256 and a nonnegative byte count")
    if source.stat().st_size != expected_size or hash_pinned_file(source, check_cancelled) != expected_sha256:
        raise WorkerError("Input changed before import")
    digest, copied = hashlib.sha256(), 0
    with source.open("rb") as src, destination.open("xb") as dst:
        for block in iter(lambda: src.read(1024 * 1024), b""):
            check()
            copied += len(block)
            if copied > expected_size:
                raise WorkerError("Input grew during import")
            digest.update(block)
            dst.write(block)
        dst.flush()
        os.fsync(dst.fileno())
    if (copied != expected_size or digest.hexdigest() != expected_sha256 or
            source.stat().st_size != expected_size or hash_pinned_file(source, check_cancelled) != expected_sha256):
        raise WorkerError("Input changed during import")
    check()


class RuntimePin:
    def __init__(self, root: str | Path, expected_manifest_sha256: str):
        requested_root = Path(root)
        reject_path_symlinks(requested_root)
        self.root = Path(root).resolve()
        self.path = self.root / "worker-manifest.json"
        if not re.fullmatch(r"[0-9a-f]{64}", expected_manifest_sha256):
            raise WorkerError("A pinned worker manifest hash is required")
        if sha256_file(self.path) != expected_manifest_sha256:
            raise WorkerError("Worker manifest differs from the Windows-selected runtime")
        self.manifest_hash = expected_manifest_sha256
        self.data = json.loads(self.path.read_text(encoding="utf-8"))
        if self.data.get("schema_version") != 1 or self.data.get("protocol_version") != PROTOCOL:
            raise WorkerError("Unsupported installed worker manifest")
        _identifier(self.data["runtime_id"], "runtime id")
        self.registry = EngineRegistry(self.data["engines_root"])
        self.fingerprint = canonical_hash(self.data)
        self.verify()

    def verify(self):
        if sha256_file(self.path) != self.manifest_hash:
            raise WorkerError("Pinned worker manifest changed")
        if "identity" in self.data:
            if self.data["identity"] != live_identity(self.data):
                raise WorkerError("Pinned Linux execution identity changed")
            if (type(self.data["system"].get("uid")) is not int
                    or self.data["system"]["uid"] != self.data["identity"]["uid"]):
                raise WorkerError("Pinned Linux identity and system UID differ")
            validate_runtime_location(str(self.root), self.data["identity"])
            reject_path_symlinks(self.root)
            reject_path_symlinks(self.path)
            reject_path_symlinks(Path(self.data["engines_root"]))
        for relative, expected in self.data["files_sha256"].items():
            if "identity" in self.data:
                reject_path_symlinks(self.root / relative)
            path = contained_path(self.root, relative)
            if not path.is_file() or sha256_file(path) != expected:
                raise WorkerError(f"Pinned worker source/fixture changed: {relative}")
        current = system_fingerprint()
        if (_pinned_part(current, on_this_linux=self.on_this_linux)
                != _pinned_part(self.data["system"], on_this_linux=self.on_this_linux)):
            raise WorkerError("Pinned Linux/Python execution environment changed")
        # Windows updates the WSL kernel by itself (6.18.40 → 54 → 58 in a month); the
        # runtime brings its own Python, loader and libraries, so only the record changes.
        self.kernel = current.get("kernel")
        for build_id, expected in self.data["engine_pins"].items():
            if "identity" in self.data:
                reject_path_symlinks(self.registry.root / build_id)
                package_manifest = self.registry.root / build_id / "engine.json"
                reject_path_symlinks(package_manifest)
                package_data = json.loads(package_manifest.read_text(encoding="utf-8"))
                for specs in (package_data.get("executables", {}), package_data.get("runtime_files", {})):
                    for spec in specs.values():
                        reject_path_symlinks(package_manifest.parent / spec["path"])
            engine = self.registry.pin(build_id)
            if "identity" in self.data:
                reject_path_symlinks(engine.root / "engine.json")
                for artifact in engine.artifacts.values():
                    reject_path_symlinks(artifact)
            if (engine.platform != "linux" or engine.upstream_commit != COMMIT or
                    engine.manifest_hash != expected["manifest_sha256"] or
                    dict(engine.hashes) != expected["artifacts"]):
                raise WorkerError("Pinned Linux engine changed")
        mem_v2 = self.mem_v2()
        if mem_v2 is not None:
            if "identity" in self.data:
                reject_path_symlinks(mem_v2.root)
            try:
                mem_v2.verify()
            except PostprocessError as error:
                raise WorkerError(str(error)) from error
            if self.data.get("engine_builds", {}).get("mem") not in self.data["engine_pins"]:
                raise WorkerError("MEM v2 runtime lacks its pinned MEM engine")
        greedy_native = self.greedy_native()
        if greedy_native is not None:
            if "identity" in self.data:
                reject_path_symlinks(greedy_native.root)
            try:
                greedy_native.verify()
            except PostprocessError as error:
                raise WorkerError(str(error)) from error
            if self.data.get("engine_builds", {}).get("greedy") not in self.data["engine_pins"]:
                raise WorkerError("Native Greedy runtime lacks its pinned Greedy engine")
        postprocess = self.postprocess()
        if postprocess is not None:
            if "identity" in self.data:
                for package in (postprocess.helpers, postprocess.krona):
                    if package is not None:
                        reject_path_symlinks(package.root)
            try:
                postprocess.verify()
            except PostprocessError as error:
                raise WorkerError(str(error)) from error

    @property
    def on_this_linux(self) -> bool:
        """The computer's own Linux, not a WSL system (platform/native.py)."""
        return native.is_native(self.data.get("distribution"))

    def mem_v2(self):
        """Pinned MEM v2 coordinator package (mpmem), if this runtime installed it."""
        config = self.data.get("mem_v2")
        if not config:
            return None
        return PinnedPackage(Path(config["mpmem"]["root"]), "tools.json", config["mpmem"]["manifest_sha256"],
                             "metapool-native-tools")

    def greedy_native(self):
        """Pinned native Greedy coordinator package (mpgreedy), if this runtime installed it."""
        config = self.data.get("greedy_native")
        if not config:
            return None
        return PinnedPackage(Path(config["mpgreedy"]["root"]), "tools.json", config["mpgreedy"]["manifest_sha256"],
                             "metapool-native-tools")

    def postprocess(self):
        """Pinned Kaiju helper/Krona packages, if this runtime installed them."""
        config = self.data.get("postprocess")
        return Postprocess.from_config(config) if config else None

    @property
    def execution_context(self):
        return {"backend": "wsl-linux-v1", "runtime_id": self.data["runtime_id"],
                "fingerprint": self.fingerprint, "worker_manifest_sha256": self.manifest_hash,
                "distribution": self.data["distribution"], "system": self.data["system"]}


def linux_memory_total_mb() -> int | None:
    """MemTotal of this Linux (the memory WSL was given), for the window's hints."""
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


class WorkerService:
    def __init__(self, runtime: RuntimePin, *, controller_factory=JobController):
        self.runtime = runtime
        self.on_this_linux = getattr(runtime, "on_this_linux", False)
        # whose programs «Debug…» waits for: any account's in MetaPool's own WSL system, this one's on Linux itself
        self._builds_of = os.getuid() if self.on_this_linux else None
        self.root = runtime.root
        self.controller = controller_factory(self.root, execution_context=runtime.execution_context)
        self.controller.registry = runtime.registry
        postprocess = getattr(runtime, "postprocess", None)
        self.controller.postprocess = postprocess() if postprocess is not None else None
        mem_v2 = getattr(runtime, "mem_v2", None)
        self.controller.mem_v2 = mem_v2() if mem_v2 is not None else None
        greedy_native = getattr(runtime, "greedy_native", None)
        self.controller.greedy_native = greedy_native() if greedy_native is not None else None
        self._import_guard = threading.Lock()
        from metapool.runtime.wsl_databases import WslDatabaseBuilder
        self.databases = WslDatabaseBuilder(runtime, self._engine, self._import_input)
        self.on_database_progress = None
        self.operation_cancel_event = None
        self._export_registration = None
        self._export_channel_nonce = secrets.token_hex(32)

    def _source_path(self, value) -> Path:
        return local_source_path(value) if self.on_this_linux else validate_source_path(value)

    def _window_directory(self, value) -> Path:
        return local_directory(value) if self.on_this_linux else mapped_local_directory(value)

    def _engine(self, build_id):
        _identifier(build_id, "engine build id")
        if build_id not in self.runtime.data["engine_pins"]:
            raise WorkerError("Engine is outside the explicitly installed runtime")
        return self.runtime.registry.pin(build_id)

    def sweep_imports(self, *, min_age_seconds=86400):
        """Remove copies of inputs that no unfinished job needs.

        An import serves create and resume; a completed job is delivered from its
        own results. Copies used within min_age_seconds stay (a create may follow
        its preflight), and so does everything while any run cannot be read.
        """
        imports = self.root / "imports"
        if imports.is_symlink() or not imports.is_dir():
            return []
        # not while a create in another process takes copies (store.imports_lock); next time
        with imports_lock(self.root, exclusive=True) as held:
            if not held:
                return []
            live = set()
            for state_path in (self.root / "runs").glob("*/state.json"):
                try:
                    if json.loads(state_path.read_text(encoding="utf-8")).get("state") == "completed":
                        continue
                    manifest = json.loads((state_path.parent / "manifest.json").read_text(encoding="utf-8"))
                    live.update(Path(pin["path"]).parent.name for pin in manifest.get("inputs", {}).values())
                except (OSError, ValueError, TypeError, KeyError, AttributeError):
                    return []
            removed, now = [], time.time()
            for entry in imports.iterdir():
                # Only what this program itself makes here: a copy of reads (64 letters of its hash) and a copy
                # in the making (.importing- and a name of 32 letters). Anything else in this folder is nobody's
                # to delete, and the sweep runs of itself, with nobody asked.
                if (entry.name in live or entry.is_symlink() or not entry.is_dir()
                        or not re.fullmatch(r"[0-9a-f]{64}|\.importing-[0-9a-f]{32}", entry.name)):
                    continue
                try:
                    if now - entry.stat().st_mtime < min_age_seconds:
                        continue
                    # renamed first, so a deletion cut short never leaves a copy that looks whole; what
                    # it leaves is swept as an unfinished copy next time
                    doomed = entry if entry.name.startswith(".importing-") else entry.rename(
                        imports / (".importing-" + uuid.uuid4().hex))
                except OSError:
                    continue
                shutil.rmtree(doomed, ignore_errors=True)
                removed.append(entry.name)
            return removed

    def hello(self):
        try:
            self.sweep_imports()
        except OSError:
            pass  # housekeeping never stops a connection
        data = self.runtime.data
        capabilities = ["build_database_v1", "catalog_pagination_v1", "bounded_export_cache_v1"]
        greedy_build = data.get("engine_builds", {}).get("greedy")
        if greedy_build in GREEDY_FRONTIER_BUILDS:
            greedy_engine = self._engine(greedy_build)
            self._require_greedy_engine(greedy_engine)
            capabilities.append("greedy_replay_v1")
            if getattr(greedy_engine, "patchset", None) in SESSION_READY_LINES:
                capabilities.append("greedy_frontier_session_v1")
            if getattr(greedy_engine, "patchset", None) in LISTING_PATCHSETS:  # v3, v4, v5 and v6
                capabilities.append("greedy_frontier_listing_v1")
        reader = getattr(self.runtime, "postprocess", None)
        postprocess = reader() if reader is not None else None
        capabilities.append("sample_batch_v1")
        capabilities.append("cancellable_requests_v1")
        capabilities.append("compact_export_v1")
        capabilities.append("analysis_turns_v1")  # plan_turns and release_run
        capabilities.append("analysis_turns_v2")  # plan_turns counts a window copy that is deleted
        capabilities.append("cleanup_v1")  # «Debug…» — cleanup_survey and cleanup
        mem_v2 = getattr(self.runtime, "mem_v2", None)
        if mem_v2 is not None and mem_v2() is not None:
            capabilities.append("mem_v2")
        greedy_native = getattr(self.runtime, "greedy_native", None)
        if greedy_native is not None and greedy_native() is not None:
            capabilities.append("greedy_native_v1")
            from metapool.results.greedy_levels import levels_supported
            if levels_supported(greedy_native()):
                capabilities.append("greedy_levels_v1")  # Greedy needs one part in memory, not all
        if postprocess is not None:
            capabilities.append("kaiju_outputs_v1")
            capabilities.append("kaiju_compare_v1")  # compare with another kaiju.out
            if postprocess.krona is not None:
                capabilities.append("krona_v1")
        result = {"protocol_version": PROTOCOL, "runtime_id": data["runtime_id"],
                "fingerprint": self.runtime.fingerprint, "upstream_commit": COMMIT,
                "worker_manifest_sha256": self.runtime.manifest_hash,
                "distribution": data["distribution"], "user": data["system"]["uid"],
                "linux_root": str(self.root), "engine_build_ids": list(data["engine_pins"]),
                "system": data["system"], "large_database_tested": False,
                "capabilities": capabilities,
                "greedy_replay_build_id": greedy_build if "greedy_replay_v1" in capabilities else None,
                "database_builder_build_id": data.get("engine_builds", {}).get("upstream"),
                "production_greedy_parts": False, "development_root_user": data["system"]["uid"] == 0,
                "memory_total_mb": linux_memory_total_mb(),
                "kernel": getattr(self.runtime, "kernel", None)}  # now; data["system"] has the pinned one
        if "identity" in data:
            # dispatch has already verified the live account against this pin.
            result["identity"] = live_identity(data)
        result["export_channel_nonce"] = self._export_nonce()
        return result

    def _export_nonce(self):
        if not hasattr(self, "_export_channel_nonce"):
            self._export_channel_nonce = secrets.token_hex(32)
        return self._export_channel_nonce

    @staticmethod
    def _require_greedy_engine(engine):
        if (engine.build_id not in GREEDY_FRONTIER_BUILDS
                or engine.upstream_commit != COMMIT or engine.platform != "linux"
                or engine.build_kind != "patched"):
            raise WorkerError(f"Greedy replay requires the pinned native Kaiju {KAIJU_VERSION} frontier build")
        engine.require(index_format=INDEX_FORMAT,
                       required_patchset=greedy_frontier_patchset(engine))

    def catalog(self, arguments=None):
        arguments = arguments or {}
        _fields(arguments, set(), {"cursor", "limit"})
        limit = arguments.get("limit", 10)
        if type(limit) is not int or not 1 <= limit <= 20:
            raise WorkerError("Catalogue page limit must be an integer from 1 to 20")
        cursor = arguments.get("cursor")
        if cursor is not None:
            _identifier(cursor, "catalogue cursor")
        builds, databases = {}, {}
        for build_id in self.runtime.data["engine_pins"]:
            engine = self._engine(build_id)
            data = json.loads((engine.root / "engine.json").read_text(encoding="utf-8"))
            builds[build_id] = dict(data, manifest_sha256=engine.manifest_hash, cli_checked=False)
        upstream = self._engine(self.runtime.data["engine_builds"]["upstream"])
        records, damaged = [], []
        for path in sorted((self.root / "databases").glob("*/database.json")):
            package = path.parent
            # The manager writes a valid ready manifest inside its private
            # staging directory before atomic publication. Only canonical
            # public version directories belong to the selectable catalogue.
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", package.name):
                continue
            # A damaged package is never selectable, but it must not hide the
            # healthy ones or the job history: it is listed apart.
            try:
                if package.is_symlink():
                    raise WorkerError("Database catalogue package cannot be a symbolic link")
                # Listing must answer within the client's RPC timeout: index contents
                # are hashed when a job pins the database, not here.
                pin = DatabaseCatalog.pin(path.parent, upstream, contents=False)
                if pin.db_id != package.name:
                    raise WorkerError("Published database directory does not match its pinned ID")
                data = json.loads(path.read_text(encoding="utf-8"))
                data["parts"] = [{key: part[key] for key in ("id", "record_count", "protein_residues", "sha256") if key in part}
                                 for part in data["parts"]]
                # RAM of the largest part (file sizes only): the window shows how
                # many parts MEM searches at once and refuses a limit below one part.
                # Only a hint: a size that cannot be read leaves it out (the job's
                # own pin still checks every file).
                from metapool.results.greedy_replay import (LOCKSTEP_MAX_INDEX_BYTES, all_parts_memory_mb,
                                                            minimum_memory_mb, part_memory_mb)
                try:
                    nodes_bytes = Path(pin.taxonomy).stat().st_size
                    sizes = [Path(part.index).stat().st_size for part in pin.parts]
                    data["part_memory_mb"] = round(max(part_memory_mb(size, nodes_bytes) for size in sizes))
                    # the smallest limit MEM and Greedy accept (a part plus its merge)
                    data["minimum_memory_mb"] = round(minimum_memory_mb(max(sizes), nodes_bytes))
                    # Greedy over all parts keeps every part loaded (above
                    # the lockstep bound); the window shows it and refuses less.
                    if len(sizes) > 1 and sum(sizes) > LOCKSTEP_MAX_INDEX_BYTES:
                        data["all_parts_memory_mb"] = round(all_parts_memory_mb(sizes, nodes_bytes))
                except (AttributeError, OSError, TypeError, ValueError):
                    pass
                # which methods the database is for (methods.json; written for
                # databases of earlier versions). Only a description: jobs check the database.
                try:
                    from metapool.database.methods import read as read_methods
                    data["methods"] = read_methods(package)
                except (OSError, ValueError, KeyError, TypeError):
                    pass
            except Exception as error:
                damaged.append({"db_id": package.name, "error": str(error)[:300]})
                continue
            data = dict(data, manifest_sha256=pin.manifest_sha256)
            size = len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            if size > MAX_DATABASE_BODY_BYTES:
                damaged.append({"db_id": package.name, "error": f"Its description (database.json) is too large to show: "
                                                                f"{size:,} bytes"})
                continue
            records.append((pin.db_id, str(path.parent), data))
        # Reported once, on the first page; bounded like every control message.
        extra = {"damaged": damaged[:20]} if damaged and cursor is None else {}
        records.sort(key=lambda item: item[0])
        if cursor is not None and not any(item[0] == cursor for item in records):
            raise WorkerError("Catalogue cursor no longer identifies a known database")
        remaining = [item for item in records if cursor is None or item[0] > cursor]
        last_id = None
        for db_id, root, data in remaining[:limit]:
            candidate = {"engines": builds, "databases": dict(databases, **{root: data}), "next_cursor": db_id, **extra}
            body = json.dumps(candidate, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
            if databases and len(body) > MAX_HISTORY_BODY_BYTES:
                break
            databases[root] = data
            last_id = db_id
        next_cursor = last_id if last_id is not None and len(databases) < len(remaining) else None
        result = {"engines": builds, "databases": databases, "next_cursor": next_cursor, **extra}
        if (len(json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"))
                > MAX_MESSAGE_BYTES - 4096):
            raise WorkerError("Engine catalogue exceeds the bounded control protocol")
        return result

    def state(self, run_id):
        record = self.controller.load(run_id)
        # Full pins remain in the immutable manifest/export bundle. A history
        # response is a bounded GUI view, not another copy of every file pin.
        return self._released({key: value for key, value in record.items() if key != "manifest"})

    def _released(self, view):
        """The release record decides, not the flag in state.json — a release cut
        short ("releasing") may have deleted files already, and the flag is written last."""
        store = getattr(self.controller, "store", None)
        try:
            if store is not None and (store.paths(view["run_id"])[0] / RELEASE_RECORD).exists():
                view["released"] = True
        except (KeyError, JobError, OSError):
            pass
        return view

    def history(self, arguments):
        _fields(arguments, set(), {"cursor", "limit"})
        limit = arguments.get("limit", 10)
        if type(limit) is not int or not 1 <= limit <= 20:
            raise WorkerError("History page limit must be an integer from 1 to 20")
        cursor = arguments.get("cursor")
        if cursor is not None:
            _identifier(cursor, "history cursor")
        # The first page reads every run; the next pages of the same refresh reuse
        # that list instead of reading every run again for each page of 10 (N²).
        cached = getattr(self, "_history_listing", None)
        if cursor is None or cached is None or time.monotonic() - cached[0] > 60:
            cached = self._history_listing = (time.monotonic(), sorted(
                self.controller.list_runs(), key=lambda run: run["run_id"], reverse=True))
        records = cached[1]
        if cursor is not None and not any(run["run_id"] == cursor for run in records):
            raise WorkerError("History cursor no longer identifies a known run")
        # Lexical run IDs are fixed identities. Newer jobs that appear between
        # requests do not duplicate already delivered rows; next refresh starts
        # at the beginning. Durably recorded state may change between pages.
        remaining = [run for run in records if cursor is None or run["run_id"] < cursor]
        page = []
        for record in remaining[:limit]:
            compact = self._released({key: value for key, value in record.items() if key != "manifest"})
            candidate = {"runs": page + [compact], "next_cursor": record["run_id"]}
            raw = json.dumps(candidate, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
            if page and len(raw) > MAX_HISTORY_BODY_BYTES:
                break
            if len(raw) > MAX_MESSAGE_BYTES - 4096:
                raise WorkerError("A single history entry exceeds the bounded control protocol")
            page.append(compact)    # a batch of many samples may fill a page alone
        next_cursor = page[-1]["run_id"] if page and len(page) < len(remaining) else None
        return {"runs": page, "next_cursor": next_cursor}

    def _import_input(self, pin, *, check_cancelled=None):
        check = check_cancelled or (lambda: None)
        check()
        _fields(pin, {"path", "sha256", "size_bytes"}, {"origin"})
        source = self._source_path(pin["path"])
        origin = pin.get("origin", pin["path"])
        if not isinstance(origin, str) or len(origin) > 4096 or any(c in origin for c in "\0\r\n"):
            raise WorkerError("Invalid original input path metadata")
        # The suffix selects the existing streaming gzip reader. Contents and
        # biological parameters are never normalized at this import boundary.
        suffix = ".gz" if source.suffix.lower() == ".gz" else ".reads"
        key = canonical_hash({"source": str(source), "origin": origin,
                              "sha256": pin["sha256"], "size_bytes": pin["size_bytes"], "suffix": suffix})
        destination = self.root / "imports" / key
        with self._import_guard:
            check()

            def taken():
                """The copy that is there, for this job too."""
                # touched before it is checked, so a release in another process keeps it
                os.utime(destination)
                receipt = json.loads((destination / "receipt.json").read_text(encoding="utf-8"))
                native = contained_path(destination, receipt["file"])
                if (receipt.get("schema_version") != 1 or receipt.get("import_id") != key
                        or receipt.get("source_path") != str(source) or receipt.get("origin") != origin
                        or receipt.get("native_path") != str(native) or receipt.get("path") != str(native)
                        or receipt.get("sha256") != pin["sha256"] or receipt.get("size_bytes") != pin["size_bytes"]
                        or native.name != "input" + suffix
                        or hash_pinned_file(native, check_cancelled) != pin["sha256"] or native.stat().st_size != pin["size_bytes"]
                        or source.stat().st_size != pin["size_bytes"] or hash_pinned_file(source, check_cancelled) != pin["sha256"]):
                    raise WorkerError("Pinned imported input or original source changed")
                os.utime(destination)  # used again: the import sweep keeps it
                return receipt
            if destination.exists():
                return taken()
            destination.parent.mkdir(parents=True, exist_ok=True)
            staging = destination.parent / (".importing-" + uuid.uuid4().hex)
            staging.mkdir()
            try:
                native = staging / ("input" + suffix)
                copy_pinned(source, native, pin["sha256"], pin["size_bytes"], check_cancelled=check_cancelled)
                receipt = {"schema_version": 1, "import_id": key, "file": native.name,
                           "native_path": str(destination / native.name), "path": str(destination / native.name),
                           "source_path": str(source),
                           "origin": origin, "sha256": pin["sha256"], "size_bytes": pin["size_bytes"]}
                atomic_json(staging / "receipt.json", receipt)
                check()
                try:
                    staging.rename(destination)
                    return receipt
                except OSError:
                    if not destination.exists():
                        raise
                # another window copied the same reads in this time, and the second of the two analyses ended here
                shutil.rmtree(staging)
                return taken()
            except Exception:
                if staging.resolve().parent != destination.parent.resolve() or not staging.name.startswith(".importing-"):
                    raise WorkerError("Import staging escapes its owned directory")
                if staging.exists():
                    shutil.rmtree(staging)
                raise

    def check_operation(self):
        """Stop of a long request (input import, database check, export): #25."""
        if self.operation_cancel_event is not None and self.operation_cancel_event.is_set():
            raise ProcessCancelled("Request was cancelled")

    def _spec(self, raw, *, check=None):
        _fields(raw, {"engine_build_id", "database_id", "input1", "profile", "mode", "memory_budget_mb"},
                {"input2", "database_root", "samples", "sample_labels"})
        engine = self._engine(raw["engine_build_id"])
        if raw["mode"] not in {"monolithic", "mem_replay", "greedy_replay"}:
            raise WorkerError("Worker supports monolithic, MEM replay or experimental Greedy replay only")
        profile = KaijuProfile(**raw["profile"])
        if raw["mode"] == "mem_replay" and profile.mode != "mem":
            raise WorkerError("MEM replay requires the MEM search profile")
        if raw["mode"] == "greedy_replay":
            if profile.mode != "greedy":
                raise WorkerError("Greedy replay requires the Greedy search profile")
            if self.runtime.data.get("engine_builds", {}).get("greedy") != engine.build_id:
                raise WorkerError("This worker runtime does not provide greedy_replay_v1")
            self._require_greedy_engine(engine)
        db_id = _identifier(raw["database_id"], "database id")
        database = contained_path(self.root / "databases", db_id)
        if raw.get("database_root") is not None and Path(raw["database_root"]).resolve() != database:
            raise WorkerError("Database must belong to this worker runtime")
        # Contents are hashed by the controller after its RAM limit check.
        pin = DatabaseCatalog.pin(database, engine, contents=False)
        if pin.db_id != db_id:  # as the catalogue says: a folder renamed by hand is another database
            raise WorkerError("Published database directory does not match its pinned ID")
        # The RAM limit and the disk reserve refuse before any input is copied:
        # a refused job must not first copy tens of GB into Linux.
        declared = [raw.get("input1"), raw.get("input2")]
        for sample in raw.get("samples", []) if isinstance(raw.get("samples"), list) else []:
            if isinstance(sample, dict):
                declared += [sample.get("input1"), sample.get("input2")]
        self.controller.refuse_before_import(
            raw["memory_budget_mb"], raw["mode"], pin, engine,
            sum(item["size_bytes"] for item in declared if isinstance(item, dict)
                and isinstance(item.get("size_bytes"), int) and not isinstance(item.get("size_bytes"), bool)))
        first = self._import_input(raw["input1"], check_cancelled=check)
        second = self._import_input(raw["input2"], check_cancelled=check) if raw.get("input2") is not None else None
        extra, receipts = [], {"input1": first, "input2": second}
        if "samples" in raw:
            samples, labels = raw["samples"], raw.get("sample_labels")
            if (not isinstance(samples, list) or not 1 <= len(samples) < MAX_BATCH_SAMPLES
                    or not isinstance(labels, list) or len(labels) != len(samples) + 1
                    or any(not isinstance(label, str) or not 0 < len(label) <= 200
                           or any(c in label for c in "\0\r\n\t") for label in labels)):
                raise WorkerError("Invalid sample batch")
            receipts["samples"] = []
            for sample in samples:
                _fields(sample, {"input1"}, {"input2"})
                if (sample.get("input2") is None) != (second is None):
                    raise WorkerError("All samples of a batch must be single-end, or all paired-end")
                one = self._import_input(sample["input1"], check_cancelled=check)
                two = self._import_input(sample["input2"], check_cancelled=check) if sample.get("input2") is not None else None
                extra.append((one["native_path"], two["native_path"] if two else None))
                receipts["samples"].append({"input1": one, "input2": two})
        elif "sample_labels" in raw:
            raise WorkerError("Sample labels need a sample batch")
        spec = JobSpec(engine.build_id, database, first["native_path"], second["native_path"] if second else None,
                       profile, raw["memory_budget_mb"], raw["mode"], extra_samples=tuple(extra),
                       sample_labels=tuple(raw.get("sample_labels", ())))
        return spec, receipts

    def plan_turns(self, arguments):
        """An analysis in turns — counts its samples where they are (nothing is copied) and
        splits them into turns that fit the disk now (runtime/turns.py). The window asks again
        before each turn, with the samples still to run and the room then."""
        from metapool.platform.disk import DRIVE_NAME, planning_room, room, volume_of
        from metapool.runtime import turns
        _fields(arguments, {"samples", "mode", "database_id", "engine_build_id", "memory_budget_mb"},
                {"output_drive", "window_copy", "task_id"})
        samples, mode = arguments["samples"], arguments["mode"]
        if not isinstance(samples, list) or not 1 <= len(samples) <= MAX_TURN_SAMPLES:
            raise WorkerError(f"An analysis in turns takes 1 to {MAX_TURN_SAMPLES} samples")
        if mode not in {"monolithic", "mem_replay", "greedy_replay"}:
            raise WorkerError("Unknown analysis mode")
        budget = arguments["memory_budget_mb"]
        if type(budget) is not int or budget <= 0:
            raise WorkerError("Memory budget must be a positive integer")
        output_drive = arguments.get("output_drive")
        if output_drive is not None and not (isinstance(output_drive, str) and re.fullmatch(DRIVE_NAME, output_drive)):
            raise WorkerError("Output drive must be a drive letter such as G:")
        # "deleted" — the window deletes its own copy of each turn once the copy saved to the
        # chosen folder is verified, so only that one stays after the turn
        window_copy = arguments.get("window_copy", "kept")
        if window_copy not in {"kept", "deleted"}:
            raise WorkerError("The window's copy is kept or deleted")
        paths = []
        for sample in samples:
            _fields(sample, {"input1"}, {"input2"})
            first = self._source_path(sample["input1"])
            second = self._source_path(sample["input2"]) if sample.get("input2") is not None else None
            paths.append((first, second))
        if len({second is None for _, second in paths}) > 1:
            raise WorkerError("All samples of a batch must be single-end, or all paired-end")
        levels = self._turns_by_levels(mode, arguments["database_id"], arguments["engine_build_id"], budget)
        rows = self._count_samples(paths)
        # the room as a job plans it (the drive's free space and the blocks the Linux disk holds)
        # and as the drive shows it (the job's start checks, the window's copies)
        space, strict = planning_room(self.root), room(self.root)
        rooms = {"planned": space.free, "strict": strict.free}
        copies = stays = 0
        if space.drive is not None:
            # the window's copy of each finished turn, and the one saved to the chosen folder,
            # are written to the drive of the Linux disk when their folders are on it; the
            # window's own does not stay after its turn when it is deleted
            delivery = getattr(self.controller, "delivery", None)
            window = int(delivery is not None and volume_of(delivery) == space.drive)
            saved = int(output_drive == space.drive)
            copies, stays = window + saved, (window if window_copy == "kept" else 0) + saved
        plan = turns.plan_turns(rows, rooms, levels=levels, copies=copies, stays=stays, most=MAX_BATCH_SAMPLES)
        need = lambda members: turns.need([rows[i] for i in members], levels=levels, copies=copies)
        return {"samples": rows, "turns": plan["turns"], "unfit": plan["unfit"],
                "needs": [need(turn) for turn in plan["turns"]], "unfit_needs": [need([i]) for i in plan["unfit"]],
                "rooms": rooms, "drive": space.drive, "levels": levels, "copies": copies, "stays": stays}

    def _turns_by_levels(self, mode, database_id, engine_build_id, budget) -> bool:
        """Whether a Greedy job of this database and memory limit runs by levels, as
        greedy_jobs.run_chunks decides it: the pinned mpgreedy can, and not every part fits the
        limit at once (METAPOOL_GREEDY_LEVELS=1/0 forces it, as there)."""
        if mode != "greedy_replay":
            return False
        from metapool.results.greedy_levels import levels_supported
        from metapool.results.greedy_replay import all_parts_memory_mb
        if not levels_supported(getattr(self.controller, "greedy_native", None)):
            return False
        forced = os.environ.get("METAPOOL_GREEDY_LEVELS")
        if forced in ("0", "1"):
            return forced == "1"
        engine = self._engine(engine_build_id)
        database = DatabaseCatalog.pin(contained_path(self.root / "databases", _identifier(database_id, "database id")),
                                       engine, contents=False)
        sizes = [part.index.stat().st_size for part in database.parts]
        return all_parts_memory_mb(sizes, database.taxonomy.stat().st_size) > budget

    def _count_samples(self, paths):
        """Each sample read once (runtime/turns.count_sample), several at a time in processes of
        their own (runtime/helpers.py); kept by path, size and time of change, so a turn planned
        again reads nothing. Python's own pool of processes started the interpreter without
        its loader; where the system's libraries are older it never started, and the pool began it
        again for ever."""
        from metapool.runtime import helpers, turns
        cache_path = self.root / "turn-counts.json"
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
            if not isinstance(cache, dict):
                cache = {}
        except (OSError, ValueError):
            cache = {}
        keys, todo = [], []
        for first, second in paths:
            # size and times of change (Linux's ctime included: a copy that keeps the times cannot
            # set it back); the bytes themselves are pinned by the SHA-256 a count returns
            key = json.dumps([[str(path)] + turns.identity(path) for path in (first, second) if path is not None])
            keys.append(key)
            cached = cache.get(key)
            if (not isinstance(cached, dict) or not isinstance(cached.get("sha256"), list)) \
                    and key not in [k for k, _ in todo]:
                todo.append((key, (str(first), str(second) if second is not None else None)))
        if todo:
            # `folder` is only a name, of this count and no other: by it a helper that was killed is found
            group = helpers.start(helpers.how_many(len(todo), os.cpu_count() or 1, most=8, worth=1),
                                  helpers.Setup(turns.__name__, "counting"), turns.counting(),
                                  folder=self.root / (".counting-" + uuid.uuid4().hex),
                                  log=self.root / "turn-counts.log", check=self.check_operation)
            try:
                counts = [(key, first, group.submit(first, second)) for key, (first, second) in todo]
                group.close()
            except BaseException as error:
                group.abort()
                if isinstance(error, ValueError):       # the sample is refused, by the name of its file
                    raise WorkerError(str(error)) from error
                raise
            for key, first, counted in counts:
                # the files as they were when the count began must be the files the key names
                if counted.result().get("identity") != [entry[1:] for entry in json.loads(key)]:
                    raise WorkerError(f"{Path(first).name}: The file changed while it was counted")
                cache[key] = counted.result()
            # the newest entries are kept: a queue planned again finds its own
            atomic_json(cache_path, dict(list(cache.items())[-512:]))
        return [dict(cache[key]) for key in keys]

    def install_tiny(self, kind):
        if kind not in {"monolithic", "two", "three"}:
            raise WorkerError("Tiny kind must be monolithic, two or three")
        upstream = self._engine(self.runtime.data["engine_builds"]["upstream"])
        db_id = "tiny-native-wsl-" + kind
        destination = self.root / "databases" / db_id
        if destination.exists():
            DatabaseCatalog.pin(destination, upstream)
        else:
            fixture = self.root / "fixtures" / "tiny"
            build_database(upstream, fixture / "mono.faa", fixture / "nodes.dmp", destination,
                           db_id, {"monolithic": 1, "two": 2, "three": 3}[kind],
                           names=fixture / "names.dmp", memory_budget_mb=1024)
        return {"database_root": str(destination), "database_id": db_id}

    def completed_inventory(self, run_id):
        state = self.controller.load(run_id)
        if state["state"] != "completed":
            raise WorkerError("Only a fully completed analysis can be exported")
        if (self.controller.store.paths(run_id)[0] / RELEASE_RECORD).exists():
            raise WorkerError(RELEASED_MESSAGE)
        # Re-enter the existing controller: its immutable source/context pins,
        # checkpoints and completion certificate are revalidated. A completed
        # job must not launch another classification process.
        self.controller.execute(run_id)
        run, _ = self.controller.store.paths(run_id)
        destination = run / "results"
        certificate = json.loads((destination / "completion.json").read_text(encoding="utf-8"))
        if (certificate.get("schema_version") != 1 or
                certificate.get("manifest_sha256") != sha256_file(run / "manifest.json") or
                not REQUIRED_RESULTS.issubset(certificate.get("files", {}))):
            raise WorkerError("Incomplete or mismatched completion certificate")
        inventory = {}
        for name, pin in certificate["files"].items():
            artifact = contained_path(destination, name)
            if Path(pin["path"]).resolve() != artifact or sha256_file(artifact) != pin["sha256"] or artifact.stat().st_size != pin["size_bytes"]:
                raise WorkerError("Completed result hash or location changed")
            inventory[name] = {"sha256": pin["sha256"], "size_bytes": pin["size_bytes"]}
        inventory["completion.json"] = {"sha256": sha256_file(destination / "completion.json"),
                                         "size_bytes": (destination / "completion.json").stat().st_size}
        # Export the immutable job manifest and current native state alongside
        # results. The client can independently verify configuration identity.
        inventory = {"results/" + name: pin for name, pin in inventory.items()}
        for name in ("manifest.json", "state.json"):
            inventory[name] = {"sha256": sha256_file(run / name), "size_bytes": (run / name).stat().st_size}
        return self.state(run_id), run, inventory, certificate

    def register_export_cache(self, arguments):
        _fields(arguments, {"cache_root", "nonce", "channel_nonce", "runtime_id", "runtime_fingerprint",
                            "worker_manifest_sha256", "linux_root", "marker_sha256"})
        expected = {"runtime_id": self.runtime.data["runtime_id"], "runtime_fingerprint": self.runtime.fingerprint,
                    "worker_manifest_sha256": self.runtime.manifest_hash, "linux_root": str(self.root),
                    "channel_nonce": self._export_nonce()}
        if any(arguments[name] != value for name, value in expected.items()):
            raise WorkerError("Export registration names another pinned worker runtime")
        nonce = arguments["nonce"]
        if not isinstance(nonce, str) or not re.fullmatch(r"[0-9a-f]{64}", nonce):
            raise WorkerError("Export registration requires a fresh session nonce")
        cache = self._window_directory(arguments["cache_root"])
        suffix = ("work", "wsl-client", self.runtime.data["runtime_id"])
        if PurePosixPath(arguments["cache_root"]).parts[-3:] != suffix:
            raise WorkerError("Export cache must end with work/wsl-client/the selected runtime ID")
        if self._export_registration is not None and arguments != self._export_registration["arguments"]:
            raise WorkerError("This worker channel is already bound to another export cache session")
        marker = cache / (".metapool-export-session-" + nonce + ".json")
        marker_bytes = export_cache_marker(arguments)
        if arguments["marker_sha256"] != hashlib.sha256(marker_bytes).hexdigest():
            raise WorkerError("Export registration marker hash differs from its runtime and nonce")
        registration = {"arguments": dict(arguments), "cache": cache, "marker": marker, "bytes": marker_bytes}
        self._verify_export_registration(registration)
        self._export_registration = registration
        self.controller.delivery = cache  # levels jobs keep room for the window's copy
        return {"cache_root": arguments["cache_root"], "runtime_id": arguments["runtime_id"],
                "nonce": nonce, "marker_sha256": arguments["marker_sha256"]}

    @staticmethod
    def _verify_export_registration(registration):
        cache, marker = registration["cache"], registration["marker"]
        reject_path_symlinks(cache)
        reject_path_symlinks(marker)
        if not cache.is_dir() or cache.resolve() != cache.absolute() or not marker.is_file():
            raise WorkerError("Export cache/marker is absent or aliases another directory")
        expected = registration["bytes"]
        if marker.stat().st_size != len(expected):
            raise WorkerError("Export cache session marker changed")
        with marker.open("rb") as stream:
            if stream.read(len(expected) + 1) != expected:
                raise WorkerError("Export cache session marker changed")

    @staticmethod
    def _export_bytes(pins) -> int:
        """What these files take on the drive: their bytes, a block and an entry each."""
        return sum(int(pin["size_bytes"]) + EXPORT_FILE_OVERHEAD for pin in pins)

    def _export_check(self, target, output, expected, later):
        """The export's own stop check, and every GUARD_SECONDS while a file is copied the room for
        the rest of it and the files after it: a large file is not copied on a
        snapshot of the drive taken before it, since the drive is shared while the copy runs."""
        from metapool.platform.disk import GUARD_SECONDS
        last = [time.monotonic()]

        def check():
            self.check_operation()
            now = time.monotonic()
            if now - last[0] < GUARD_SECONDS:
                return
            last[0] = now
            try:
                written = output.stat().st_size
            except OSError:
                written = 0
            rest = {"size_bytes": max(0, int(expected["size_bytes"]) - written)}
            self._check_export_room(target, None, left=[rest] + later)
        return check

    @classmethod
    def _check_export_room(cls, target, inventory, *, left=None):
        """Refuses the copy before its first byte when it would leave the drive below the floor;
        and again before each file (`left`: the files still to copy), since the drive
        is shared with everything else Windows writes while a long copy runs."""
        from metapool.platform.disk import FLOOR, gib, shown_drive, volume_of
        size = cls._export_bytes(inventory.values() if left is None else left) + EXPORT_RECEIPT_RESERVE
        free = shutil.disk_usage(target).free
        if free - size < FLOOR:
            raise WorkerError(EXPORT_SPACE_MESSAGE.format(size=gib(size), drive=shown_drive(volume_of(target) or str(target), target),
                                                          free=gib(free), floor=gib(FLOOR)))

    def export_results(self, run_id, destination, *, compact=False):
        # The client creates a unique empty Windows staging directory. No
        # rename/publication is attempted by Linux on DrvFs.
        if self._export_registration is None:
            if "identity" in self.runtime.data:
                raise WorkerError("This worker requires export cache registration before delivery")
            allowed = Path(self.runtime.data["windows_project_mount"]) / "work" / "wsl-client"
            target = Path(destination)
            if (".." in target.parts or target.is_symlink() or not target.is_dir() or
                    target.resolve() == allowed.resolve() or not target.resolve().is_relative_to(allowed.resolve())
                    or any(target.iterdir())):
                raise WorkerError("Export requires an existing empty client staging folder")
        else:
            self._verify_export_registration(self._export_registration)
            target = self._window_directory(destination)
            reject_path_symlinks(target)
            cache = self._export_registration["cache"]
            if (target.parent != cache or not re.fullmatch(r"\." + re.escape(run_id) + r"\.transfer-[0-9a-f]{32}", target.name)
                    or not target.is_dir() or target.resolve() != target.absolute() or any(target.iterdir())):
                raise WorkerError("Export requires an empty private incoming sibling inside its registered cache")
        target = target.resolve()
        state, source, inventory, certificate = self.completed_inventory(run_id)
        self._check_export_room(target, inventory)
        names = list(inventory)
        for index, (name, expected) in enumerate(inventory.items()):
            later = [inventory[item] for item in names[index + 1:]]
            if index:
                self._check_export_room(target, inventory, left=[expected] + later)
            artifact, output = contained_path(source, name), contained_path(target, name)
            output.parent.mkdir(parents=True, exist_ok=True)
            copy_pinned(artifact, output, expected["sha256"], expected["size_bytes"],
                        check_cancelled=self._export_check(target, output, expected, later))
        self.runtime.verify()
        if self._export_registration is not None:
            self._verify_export_registration(self._export_registration)
        receipt = {"schema_version": 1, "run_id": run_id,
                   "runtime_id": self.runtime.data["runtime_id"], "inventory": inventory,
                   "completion_sha256": inventory["results/completion.json"]["sha256"],
                   "manifest_sha256": certificate["manifest_sha256"], "state": state}
        receipt["classification_path"] = str(source / "results" / "classification.tsv")
        atomic_json(target / "export-receipt.json", receipt)
        receipt["receipt_sha256"] = sha256_file(target / "export-receipt.json")
        if compact:
            # A large batch has thousands of files: the full inventory stays in
            # the transferred receipt file, which this hash pins; the protocol
            # message keeps its bound.
            receipt = {key: value for key, value in receipt.items() if key != "inventory"}
            receipt["inventory_count"] = len(inventory)
        return receipt

    def compare_kaiju_out(self, arguments):
        """A finished result against another Kaiju output (e.g. the monolith).

        The other file is imported like an input (pinned copy); its rank tables
        are built with this result's own taxonomy. Nothing in the result changes;
        what is made stays in runs/<id>/comparisons/<import id>[-s<sample>]/."""
        from metapool.results.compare_kaiju import compare_with_other, comparison_folder
        from metapool.results.ranks import SUMMARY_RANKS
        _fields(arguments, {"run_id", "input"}, {"sample", "task_id"})
        run_id = _identifier(arguments["run_id"], "run id")
        sample = arguments.get("sample")
        if sample is not None and (isinstance(sample, bool) or not isinstance(sample, int) or not 1 <= sample <= 9999):
            raise WorkerError("Sample number must be a positive integer")
        postprocess = self.controller.postprocess
        if postprocess is None:
            raise WorkerError("This runtime has no Kaiju helper tools for a comparison")
        check = self.check_operation
        _, run, _, _ = self.completed_inventory(run_id)  # revalidates the finished result
        results = run / "results"
        ours = results / "samples" / f"{sample:02d}" / "kaiju" if sample else results / "kaiju"
        if not (ours / "kaiju.out").is_file():
            raise WorkerError("This result has no Kaiju files" + (" for that sample" if sample else
                              "; for a batch choose a sample"))
        database = self.controller.finished_database(self.controller.store.manifest(run_id))
        commands = []

        def run_tool(argv):
            check()
            done = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=6 * 3600,
                                  env={"PATH": "/usr/bin:/bin", "LC_ALL": "C", "LANG": "C"})
            commands.append({"argv": argv, "returncode": done.returncode, "stderr": done.stderr[-2000:]})
            if done.returncode:
                raise WorkerError(f"kaiju2table failed ({done.returncode}): {done.stderr[-300:]}")
        postprocess.verify()
        with imports_lock(self.root, exclusive=False):      # the sweep does not take the copy while it is read
            receipt = self._import_input(arguments["input"], check_cancelled=check)
            # With the sample's number: another sample of this batch compared with the same file keeps its
            # own folder, and neither comparison takes the place of the other.
            with comparison_folder(run, receipt["import_id"] + (f"-s{sample:02d}" if sample else "")) as work:
                report = compare_with_other(ours_kaiju=ours, other=Path(receipt["native_path"]), work=work,
                                            nodes=database.taxonomy, names=database.names,
                                            kaiju2table=postprocess.helpers.root / "bin" / "kaiju2table",
                                            ranks=SUMMARY_RANKS, run_tool=run_tool, check=check)
                report.update(run_id=run_id, sample=sample,
                              other={key: receipt[key] for key in ("origin", "sha256", "size_bytes")},
                              metapool_kaiju_out_sha256=sha256_file(ours / "kaiju.out"),
                              taxonomy={"nodes_sha256": database.taxonomy_sha256, "names_sha256": database.names_sha256})
                atomic_json(work / "comparison.json", dict(report, commands=commands))
        return report

    def _created_for(self, key):
        """The job a create with this request key made, if any: the key is in its manifest,
        written in the same step as the job itself, so a job is never made without it. A job whose
        creation was cut short — its manifest written, its manifest hash or state not — is not one: it never ran and cannot load, so a create asked again makes the job anew."""
        runs = self.controller.store.runs_root
        for manifest in sorted(runs.glob("*/manifest.json")) if runs.is_dir() else []:
            try:
                if json.loads(manifest.read_text(encoding="utf-8")).get("request_key") != key:
                    continue
                self.controller.store.load(manifest.parent.name)
            except (OSError, ValueError, AttributeError, KeyError, TypeError, JobError):
                continue
            return manifest.parent.name
        return None

    def find_created(self, arguments):
        """The job a create with this request key made, asked before the window reads the
        inputs again — a lost answer is recovered even when an original has changed or gone since; None when there is none, and the window may then create it."""
        _fields(arguments, {"request_key"})
        key = arguments["request_key"]
        if not isinstance(key, str) or not re.fullmatch(REQUEST_KEY, key):
            raise WorkerError("Invalid job request key")
        existing = self._created_for(key)
        if existing is None:
            return {"run_id": None}
        return {"run_id": existing, "state": self.state(existing),
                "input_receipts": self.controller.store.manifest(existing).get("input_provenance")}

    def linux_drive(self, arguments):
        """The Windows drive that holds the Linux disk (None: not found), asked before a turn
        is saved — also when the window goes on with a turn planned in an earlier session."""
        from metapool.platform.disk import room
        _fields(arguments, set())
        return {"drive": room(self.root).drive}

    def _live_imports(self):
        """Imports that a job which has not completed still needs; None when a job cannot be read."""
        live = set()
        for state_path in self.controller.store.runs_root.glob("*/state.json"):
            try:
                if json.loads(state_path.read_text(encoding="utf-8")).get("state") == "completed":
                    continue
                manifest = json.loads((state_path.parent / "manifest.json").read_text(encoding="utf-8"))
                live.update(Path(pin["path"]).parent.name for pin in manifest.get("inputs", {}).values())
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                return None
        return live

    def release_run(self, arguments):
        """An analysis in turns frees the Linux disk of a finished turn for the next one.

        Nothing is deleted until the window's copy of the results — the bundle published in the
        cache registered by this window — has been read again from here, every file of it, and
        found equal byte for byte (SHA-256) to the completion certificate of this job, by the same
        rules the window applies (wsl_client.verify_result_bundle). A record of the release is
        written before the first deletion, so a release that is stopped is finished when asked
        again. Kept: the manifest, the state, the commands, the logs, the certificate and the
        lock; deleted: the results, the canonical inputs and chunks of the work folder, and the
        imports of the inputs that no other unfinished job uses. Completed is completed still: the
        window opens its copy, and an export from Linux is refused (RELEASED_MESSAGE)."""
        from metapool.platform.wsl_client import verify_result_bundle
        _fields(arguments, {"run_id"}, {"task_id"})
        run_id = _identifier(arguments["run_id"], "run id")
        if self._export_registration is None:
            raise WorkerError("Releasing an analysis needs the window's registered result cache")
        self._verify_export_registration(self._export_registration)
        bundle = contained_path(self._export_registration["cache"], run_id)
        reject_path_symlinks(bundle)
        store = self.controller.store
        run, work = store.paths(run_id)
        record_path = run / RELEASE_RECORD
        with store.acquire(run_id):
            if store.load(run_id).get("state") != "completed":
                raise WorkerError("Only a completed analysis can be released")
            try:
                record = json.loads(record_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                record = None
            if record is not None and record.get("state") == "released":
                if not store.load(run_id).get("released"):
                    store.update(run_id, released=True)   # stopped between the two writes
                return {"run_id": run_id, "released": True, "freed_bytes": record.get("freed_bytes", 0)}
            if not bundle.is_dir() or not (bundle / "export-receipt.json").is_file():
                raise WorkerError("The window's copy of this analysis is missing; nothing was deleted")
            receipt = json.loads((bundle / "export-receipt.json").read_text(encoding="utf-8"))
            if not isinstance(receipt, dict):
                raise WorkerError("The window's copy of this analysis has no valid receipt; nothing was deleted")
            receipt["receipt_sha256"] = sha256_file(bundle / "export-receipt.json")
            verify_result_bundle(bundle, receipt, run_id=run_id, runtime_id=self.runtime.data["runtime_id"],
                                 linux_root=str(self.root), runtime_fingerprint=self.runtime.fingerprint,
                                 worker_manifest_sha256=self.runtime.manifest_hash)
            # ... and that copy is of this very job: its configuration and its certificate as kept here
            if (receipt["inventory"]["manifest.json"]["sha256"] != sha256_file(run / "manifest.json")
                    or receipt["completion_sha256"] != sha256_file(run / "results" / "completion.json")):
                raise WorkerError("The window's copy belongs to another job; nothing was deleted")
            self.check_operation()
            if record is None:
                record = {"schema_version": 1, "run_id": run_id, "state": "releasing", "bundle": str(bundle),
                          "receipt_sha256": receipt["receipt_sha256"], "started_at": utc_now(), "freed_bytes": 0}
                atomic_json(record_path, record)
            freed = self._release_files(run, work, store.manifest(run_id))
            record.update(state="released", released_at=utc_now(), freed_bytes=int(record.get("freed_bytes", 0)) + freed)
            atomic_json(record_path, record)
            store.update(run_id, released=True)
        return {"run_id": run_id, "released": True, "freed_bytes": record["freed_bytes"]}

    def _release_files(self, run, work, manifest) -> int:
        freed = 0

        def remove(path):
            nonlocal freed
            if path.is_symlink() or path.is_file():
                freed += 0 if path.is_symlink() else path.stat().st_size
                path.unlink()
            elif path.is_dir():
                for item in path.rglob("*"):
                    try:
                        if item.is_file() and not item.is_symlink():
                            freed += item.stat().st_size
                    except OSError:
                        continue
                shutil.rmtree(path)

        results = run / "results"
        for entry in sorted(results.iterdir()) if results.is_dir() and not results.is_symlink() else []:
            if entry.name != "completion.json":
                remove(entry)
        # comparisons/ stays: its reports and rank tables are in no copy the window keeps,
        # and they are small (the other output's copy is deleted when its comparison is done)
        # the lock stays: unlinked while held, another process could lock a new file
        for entry in sorted(work.iterdir()) if work.is_dir() and not work.is_symlink() else []:
            if entry.name not in {"worker.lock", "active.lock"}:
                remove(entry)
        mine = {Path(pin["path"]).parent.name for pin in manifest.get("inputs", {}).values()
                if isinstance(pin, dict) and isinstance(pin.get("path"), str)}
        imports = self.controller.store.project_root / "imports"
        if imports.is_symlink():
            return freed  # as the sweep: not the folder this runtime made
        created = (run / "manifest.json").stat().st_mtime
        # a create in another process may be taking one of these copies now (store.imports_lock)
        with self._import_guard, imports_lock(self.controller.store.project_root, exclusive=True) as held:
            if not held:
                return freed  # the sweep takes them later
            live = self._live_imports()
            if live is None:
                return freed  # a job cannot be read: its inputs might be these; the sweep takes them later
            for name in sorted(mine - live):
                entry = imports / name
                if not (re.fullmatch(r"[0-9a-f]{64}", name) and entry.is_dir() and not entry.is_symlink()
                        and entry.resolve().parent == imports.resolve()):
                    continue
                # a create in another process (another window, the command line) that took
                # this copy after this job was made may not have published its job yet; taking a
                # copy touches it (_import_input), so a copy touched since stays for the sweep
                if entry.stat().st_mtime > created:
                    continue
                # renamed first, as the sweep does. A deletion cut short left a folder under the
                # copy's own name without its file, and the next analysis of the same reads failed on it
                remove(entry.rename(imports / (".importing-" + uuid.uuid4().hex)))
        return freed

    def _disk_facts(self):
        """The Linux disk as «Debug…» shows it: what can be written now (disk.room), the Windows drive
        that holds the disk's file and its free space, and how much compacting that file would give back —
        the file's size less what Linux uses (about: the file system keeps some room of its own)."""
        from metapool.platform.disk import linux_disk_file, room
        root = self.controller.store.project_root
        space = room(root)
        usage = shutil.disk_usage(root)
        disk = linux_disk_file()
        size = None
        if disk is not None:
            try:
                info = disk.stat()
                size = min(info.st_size, info.st_blocks * 512) if getattr(info, "st_blocks", 0) else info.st_size
            except OSError:
                size = None
        return {"drive": space.drive, "windows_free": space.windows, "writable": space.free,
                "linux_free": usage.free, "linux_used": usage.used,
                "disk_file": str(disk) if disk is not None else None, "disk_bytes": size,
                "compactable": max(0, size - usage.used) if size is not None else None}

    def cleanup_survey(self, arguments):
        """«Debug…»: what this runtime's analyses and the account's other runtimes hold on the Linux disk
        (runtime/cleanup.py), with the disk itself; nothing is changed."""
        from metapool.runtime import cleanup
        _fields(arguments, set(), {"task_id"})
        store = self.controller.store
        listing = cleanup.processes(self._builds_of)
        value = cleanup.survey(store, check=self.check_operation)
        value["runtimes"] = cleanup.other_runtimes(store.project_root, listing, check=self.check_operation)
        value["runtime_number"] = cleanup.runtime_number(Path(store.project_root))
        value["others_running"] = len(cleanup.metapool_processes(listing)) + len(cleanup.builders(listing))
        value["disk"] = self._disk_facts()
        value["more"] = 0
        # bounded like every control message: the oldest jobs are left out first (the window says how many)
        while len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")) > MAX_SURVEY_BYTES:
            if not value["items"]:
                raise WorkerError("The survey of the Linux disk exceeds the bounded control protocol")
            cut = max(1, len(value["items"]) // 8)
            value["items"], value["more"] = value["items"][:-cut], value["more"] + cut
        return value

    def cleanup(self, arguments):
        """«Debug…»: deletes what the user picked (runtime/cleanup.py says what may go and what never does).
        Each item is deleted or refused on its own; a refusal is reported and the rest go on. A stop takes
        effect between items."""
        from metapool.runtime import cleanup
        _fields(arguments, set(), {"runs", "finished", "runtimes", "imports", "trash", "task_id"})
        runs, finished = arguments.get("runs", []), arguments.get("finished", [])
        runtimes = arguments.get("runtimes", [])
        imports, trash = arguments.get("imports", False), arguments.get("trash", False)
        if (not isinstance(runs, list) or len(runs) > 1000 or not isinstance(finished, list) or len(finished) > 1000
                or not isinstance(runtimes, list) or len(runtimes) > 100
                or any(type(number) is not int or number < 0 for number in runtimes)
                or type(imports) is not bool or type(trash) is not bool):
            raise WorkerError("Malformed cleanup request")
        runs = [_identifier(run_id, "run id") for run_id in runs]
        finished = [_identifier(run_id, "run id") for run_id in finished]
        store = self.controller.store
        done, failed = [], []

        def attempt(label, action):
            try:
                with self._import_guard:          # no copy of reads is taken while one is deleted
                    freed = action()
            except cleanup.PartialDeletion as error:
                # moved to the hidden folder of deletions (gone from every list), but not all of it deleted:
                # what was freed is counted, and the window says what is left
                done.append({"item": label, "freed_bytes": int(error.freed)})
                failed.append({"item": label, "error": str(error)[:400]})
                return
            except (cleanup.CleanupError, JobError, WorkerError, OSError, ValueError, TypeError, KeyError) as error:
                failed.append({"item": label, "error": str(error)[:400]})
                return
            done.append({"item": label, "freed_bytes": int(freed)})

        steps = [(run_id, lambda run_id=run_id: cleanup.delete_run(store, run_id)) for run_id in runs]
        steps += [(run_id, lambda run_id=run_id: cleanup.delete_finished_work(store, run_id)) for run_id in finished]
        if trash:
            steps.append(("trash", lambda: cleanup.delete_trash(store)))
        if imports:
            steps.append(("imports", lambda: cleanup.delete_free_imports(store, cleanup.processes(self._builds_of))))
        steps += [(f"runtime-v{number}", lambda number=number: cleanup.delete_runtime_analyses(
            store.project_root, number, cleanup.processes(self._builds_of))) for number in runtimes]
        stopped = False
        try:
            for label, action in steps:
                try:
                    self.check_operation()
                except ProcessCancelled:
                    stopped = True        # what was deleted before the stop is reported, the rest is kept
                    break
                attempt(label, action)
        finally:
            self._history_listing = None      # the job list changed: the next page reads it again
        return {"freed_bytes": sum(item["freed_bytes"] for item in done), "done": done, "failed": failed,
                "stopped": stopped, "disk": self._disk_facts()}

    def dispatch(self, operation, arguments):
        if operation == "cancel":
            if set(arguments) == {"task_id"}:
                task_id = _identifier(arguments["task_id"], "database task id")
                self.databases.cancel()
                return {"task_id": task_id, "accepted": True}
            _fields(arguments, {"run_id"})
            run_id = _identifier(arguments["run_id"], "run id")
            # Stopping our owned process must remain possible even after an
            # external mutation invalidates the runtime's execution pins.
            self.controller.cancel()
            return {"run_id": run_id, "accepted": True}
        self.runtime.verify()
        if operation == "build_database":
            with imports_lock(self.root, exclusive=False):      # its sources are copies too, read again at the end
                return self.databases.build(arguments, on_progress=self.on_database_progress,
                                            cancel_event=self.operation_cancel_event)
        if operation == "list_runs":
            return self.history(arguments)
        if operation == "catalog":
            return self.catalog(arguments)
        if operation == "hello":
            _fields(arguments, set())
            return self.hello()
        if operation == "register_export_cache":
            return self.register_export_cache(arguments)
        if operation == "inspect":
            _fields(arguments, {"build_id"}, {"mode", "search_mode"})
            engine = self._engine(arguments["build_id"])
            mode = arguments.get("mode", "monolithic")
            if mode not in {"monolithic", "mem_replay", "greedy_replay"}:
                raise WorkerError("Unsupported execution mode")
            search_mode = arguments.get("search_mode", "mem")
            if mode == "greedy_replay":
                if search_mode != "greedy":
                    raise WorkerError("Greedy replay requires the Greedy search profile")
                if self.runtime.data.get("engine_builds", {}).get("greedy") != engine.build_id:
                    raise WorkerError("This worker runtime does not provide greedy_replay_v1")
                self._require_greedy_engine(engine)
            if mode == "mem_replay" and search_mode != "mem":
                raise WorkerError("MEM replay requires the MEM search profile")
            # MEM over parts is MEM v2 only
            result = KaijuAdapter(engine).inspect_engine(required_mem_lengths=mode == "mem_replay",
                                                        required_greedy_frontier=mode == "greedy_replay")
            return dict(result, manifest_sha256=engine.manifest_hash)
        if operation == "install_tiny":
            _fields(arguments, {"kind"})
            return self.install_tiny(arguments["kind"])
        if operation in {"preflight", "create"}:
            _fields(arguments, {"spec"}, {"task_id", "request_key", "output_drive"})
            key = arguments.get("request_key")
            output_drive = arguments.get("output_drive")
            from metapool.platform.disk import DRIVE_NAME
            if output_drive is not None and (operation != "create" or not isinstance(output_drive, str)
                                             or not re.fullmatch(DRIVE_NAME, output_drive)):
                raise WorkerError("Output drive must be a drive letter such as G:")
            if key is not None:
                # the window's analysis in turns names each turn's job; asked again
                # (its answer was lost), the job created then is answered, not a second one made
                if operation != "create" or not isinstance(key, str) or not re.fullmatch(REQUEST_KEY, key):
                    raise WorkerError("Invalid job request key")
                existing = self._created_for(key)
                if existing is not None:
                    return {"run_id": existing, "state": self.state(existing),
                            "input_receipts": self.controller.store.manifest(existing).get("input_provenance")}
            # the copies of reads taken here are not deleted by another process (a release,
            # «Debug…», the sweep) until the job naming them is published (store.imports_lock)
            with imports_lock(self.root, exclusive=False):
                spec, receipts = self._spec(arguments["spec"], check=self.check_operation)
                self.runtime.verify()
                if operation == "preflight":
                    return dict(self.controller.preflight(spec, check_cancelled=self.check_operation),
                                input_receipts=receipts)
                run_id = self.controller.create(spec, input_provenance=receipts, check_cancelled=self.check_operation,
                                                request_key=key, output_drive=output_drive)
            return {"run_id": run_id, "state": self.state(run_id), "input_receipts": receipts}
        if operation == "release_run":
            return self.release_run(arguments)
        if operation == "find_created":
            return self.find_created(arguments)
        if operation == "linux_drive":
            return self.linux_drive(arguments)
        if operation == "compare_kaiju_out":
            return self.compare_kaiju_out(arguments)
        if operation == "plan_turns":
            return self.plan_turns(arguments)
        if operation == "cleanup_survey":
            return self.cleanup_survey(arguments)
        if operation == "cleanup":
            return self.cleanup(arguments)
        if operation in {"execute", "status", "cancel", "export_results"}:
            _fields(arguments, {"run_id"}, {"destination", "compact", "task_id"} if operation == "export_results" else ())
            run_id = _identifier(arguments["run_id"], "run id")
            if operation == "execute":
                path = self.controller.execute(run_id, cancel_event=self.operation_cancel_event)
                self.runtime.verify()
                return {"run_id": run_id, "classification_path": str(path), "result_path": str(path),
                        "state": self.state(run_id)}
            if operation == "status":
                return {"run_id": run_id, "state": self.state(run_id)}
            if operation == "export_results":
                if "destination" not in arguments:
                    raise WorkerError("Export destination is required")
                compact = arguments.get("compact", False)
                if not isinstance(compact, bool):
                    raise WorkerError("Export compact flag must be true or false")
                return self.export_results(run_id, arguments["destination"], compact=compact)
            self.controller.cancel()
            return {"run_id": run_id, "accepted": True}
        raise WorkerError("Unsupported worker operation")


THREADED_OPERATIONS = {"execute", "build_database", "preflight", "create", "export_results", "compare_kaiju_out",
                       "plan_turns", "release_run", "cleanup_survey", "cleanup"}


class WorkerServer:
    """A bounded writer isolates engine progress from a slow GUI reader."""
    def __init__(self, service: WorkerService, input_stream, output_stream):
        self.service, self.input, self.output = service, input_stream, output_stream
        self.events = queue.Queue(maxsize=128)
        self.disconnected = threading.Event()
        self.cancel_requested = threading.Event()
        self._thread = None
        # Busy from dispatch until the final reply is queued; then free, so the
        # client's next request is never refused by a thread still finishing.
        self._busy = False
        self._busy_lock = threading.Lock()
        self._execute_id = self._run_id = None
        self._operation = self._task_id = None
        self._sequence = 0
        self._seen = set()
        # Names of long requests the window stopped before they arrived here (serve).
        self._stopped_before_start: set[str] = set()
        self.service.controller.on_progress = self.progress
        self.service.on_database_progress = self.database_progress
        # One owned operation token is reset by the reader before dispatch.
        # Startup code must never erase a cancel/EOF accepted after that reset.
        self.service.operation_cancel_event = self.cancel_requested

    def _stop_before_it_starts(self, arguments) -> None:
        """A Stop that outran the request it names.

        The window gives a long request a name of its own and can stop it by that name while it runs. Pressed
        in the moment between the name and the request's arrival here, the Stop finds nothing of that name
        and is refused - and the window cannot read the refusal: it asks and goes on. So the name is kept,
        and the request is refused when it comes (serve), before anything of it is done.
        """
        asked = arguments.get("task_id")
        if (set(arguments) == {"task_id"} and self._task_id is None and isinstance(asked, str)
                and len(asked) == 32 and all(letter in "0123456789abcdef" for letter in asked)):
            if len(self._stopped_before_start) >= 32:
                self._stopped_before_start.clear()   # a window that stops requests it never sends is no reason to grow
            self._stopped_before_start.add(asked)

    def progress(self, event):
        if self._execute_id is None or self._operation != "execute":
            return
        self._sequence += 1
        self.send({"protocol": PROTOCOL, "id": self._execute_id, "type": "progress",
                   "sequence": self._sequence, "run_id": self._run_id,
                   "state": event.state.value, "completed_parts": event.completed_parts,
                   "total_parts": event.total_parts, "message": event.message,
                   "result_path": str(event.result_path) if event.result_path else None}, progress=True)

    def database_progress(self, event):
        if self._execute_id is None or self._operation != "build_database" or event["task_id"] != self._task_id:
            return
        self._sequence += 1
        self.send({"protocol": PROTOCOL, "id": self._execute_id, "type": "progress", "scope": "database",
                   "sequence": self._sequence, **event}, progress=True)

    def cancel_active(self):
        if self._operation == "build_database":
            self.service.databases.cancel()
        elif self._operation == "execute":
            self.service.controller.cancel()
        # preflight, create and export_results check cancel_requested themselves.

    def send(self, value, *, progress=False):
        if self.disconnected.is_set():
            return
        try:
            data = encode_message(value)
            if progress:
                self.events.put_nowait(data)
            else:
                self.events.put(data, timeout=2)
        except queue.Full:
            if not progress:
                self.disconnect()
        except WorkerError as error:
            if value.get("type") == "response" and value.get("ok"):
                self.send({"protocol": PROTOCOL, "id": value["id"], "type": "response", "ok": False,
                           "error": {"type": type(error).__name__, "message": str(error)}})
            else:
                self.disconnect()

    def disconnect(self):
        self.disconnected.set()
        self.cancel_requested.set()
        self.cancel_active()

    def writer(self):
        try:
            while True:
                data = self.events.get()
                if data is None:
                    return
                self.output.write(data)
                self.output.flush()
        except (OSError, ValueError):
            self.disconnect()

    def response_for(self, request):
        try:
            result = self.service.dispatch(request["operation"], request["arguments"])
            return {"protocol": PROTOCOL, "id": request["id"], "type": "response", "ok": True, "result": result}
        except Exception as error:
            return {"protocol": PROTOCOL, "id": request["id"], "type": "response", "ok": False,
                    "error": {"type": type(error).__name__, "message": str(error)[:4000]}}

    def respond(self, request):
        self.send(self.response_for(request))

    def execute(self, request):
        done = threading.Event()
        # Real controller/builder use our persistent owned token without a
        # startup clear. Keep this monitor for compatible service adapters;
        # production cancellation correctness does not depend on its timing.
        def maintain_cancel():
            while not done.wait(0.02):
                # Under the lock, and `done` looked at again there: between the look at the flag and the
                # cancelling, this request can end and the next one begin (which has cleared the flag and made
                # itself the active one), and that one would be stopped although nobody asked for it.
                with self._busy_lock:
                    if self.cancel_requested.is_set() and not done.is_set():
                        self.cancel_active()
        monitor = threading.Thread(target=maintain_cancel, name="worker-cancel-monitor", daemon=True)
        monitor.start()
        try:
            response = self.response_for(request)
        finally:
            done.set()      # the monitor sees it under the lock this takes next: it cancels nothing after it
            with self._busy_lock:
                self._execute_id = self._run_id = None
                self._operation = self._task_id = None
                self._busy = False
        self.send(response)
        monitor.join(timeout=1)

    def serve(self):
        writer = threading.Thread(target=self.writer, name="worker-protocol-writer", daemon=True)
        writer.start()
        try:
            while not self.disconnected.is_set():
                line = self.input.readline(MAX_MESSAGE_BYTES + 1)
                if not line:
                    self.disconnect()
                    break
                try:
                    request = decode_request(line)
                    if request["id"] in self._seen or len(self._seen) >= MAX_SESSION_REQUESTS:
                        raise WorkerError("Repeated request id or session request limit")
                    self._seen.add(request["id"])
                except Exception as error:
                    # Malformed or overlong frames cannot safely be resynced.
                    self.send({"protocol": PROTOCOL, "id": "protocol-error", "type": "response", "ok": False,
                               "error": {"type": type(error).__name__, "message": str(error)[:4000]}})
                    self.disconnect()
                    break
                try:
                    with self._busy_lock:
                        active = self._busy
                    if active and request["operation"] not in {"hello", "status", "cancel"}:
                        raise WorkerError("This worker is already executing an analysis")
                    if request["operation"] == "cancel":
                        owner_key, owner = ("run_id", self._run_id) if self._operation == "execute" else ("task_id", self._task_id)
                        if set(request["arguments"]) != {owner_key} or owner is None or request["arguments"].get(owner_key) != owner:
                            self._stop_before_it_starts(request["arguments"])
                            raise WorkerError("Cancel request does not own the active run or database task")
                    if request["operation"] in THREADED_OPERATIONS:
                        asked = request["arguments"].get("task_id")
                        if isinstance(asked, str) and asked in self._stopped_before_start:
                            # Stop was pressed while this request was on its way here (below): it is
                            # not begun, so nothing of it is done or deleted.
                            self._stopped_before_start.discard(asked)
                            raise ProcessCancelled("Request was cancelled")
                        # Long requests run beside the reader, so a cancel is read
                        # while inputs are copied or a database is checked.
                        self.cancel_requested.clear()
                        execute = request["operation"] == "execute"
                        with self._busy_lock:
                            self._busy = True
                            self._execute_id = request["id"]
                            self._run_id = request["arguments"].get("run_id") if execute else None
                            self._operation = request["operation"]
                            self._task_id = None if execute else request["arguments"].get("task_id")
                        self._thread = threading.Thread(target=self.execute, args=(request,), name="native-job", daemon=False)
                        self._thread.start()
                    else:
                        if request["operation"] == "cancel":
                            self.cancel_requested.set()
                        self.respond(request)
                except Exception as error:
                    self.send({"protocol": PROTOCOL, "id": request["id"], "type": "response", "ok": False,
                               "error": {"type": type(error).__name__, "message": str(error)[:4000]}})
        finally:
            if self._thread is not None:
                self.cancel_active()
                self._thread.join(timeout=15)
            try:
                self.events.put(None, timeout=1)
            except queue.Full:
                pass
            writer.join(timeout=2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--manifest-sha256", required=True)
    args = parser.parse_args()
    if not sys.platform.startswith("linux"):
        raise WorkerError("The production worker runs inside the explicitly selected Linux distro")
    runtime = RuntimePin(args.root, args.manifest_sha256)
    if not runtime.on_this_linux and os.environ.get("WSL_DISTRO_NAME") != runtime.data["distribution"]:
        raise WorkerError("Worker started in another WSL distribution")
    more_open_files()
    use_hash_store(default_hash_store())
    WorkerServer(WorkerService(runtime), sys.stdin.buffer, sys.stdout.buffer).serve()


if __name__ == "__main__":
    main()
