"""Windows control client for an explicitly pinned native WSL worker.

The worker alone owns Linux processes, inputs, locks and checkpoints. Windows
receives bounded JSON control messages and publishes only verified result
bundles. No shell, engine fallback, distribution default or protection change
is used. Cached GUI views never perform RPC or inspect Linux PID ownership.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import copy
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import queue
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import uuid

from metapool.core.files import publish_directory, staging_directory, with_lock_retry
from metapool.core.models import RunState
from metapool.core.winpaths import io_path, public_path
from metapool.engines.kaiju.adapter import GREEDY_FRONTIER_BUILDS, REMOVED_GREEDY_BUILDS
from metapool.engines.kaiju.registry import contained_path, sha256_file
from metapool.kaiju_pins import COMMIT
from metapool.gui.contracts import ProgressEvent
from metapool.platform import native
from metapool.platform.disk import DRIVE_NAME
from metapool.platform.process import ProcessCancelled
from metapool.platform.unfinished import claimed, claims_of, sweep
from metapool.platform.wsl import decode_wsl_output
from metapool.results.folder import HeldFiles, SavedCopyError, krona_chart, saved_name, settle_names, verify_saved_folder
from metapool.runtime.jobs import JobSpec
from metapool.runtime.store import JobError, atomic_json

PROTOCOL = 1
# One control frame; 64 KiB did not hold the input receipts of a 64-sample paired
# batch. Bulk data never travels in frames.
MAX_MESSAGE_BYTES = 1024 * 1024
# A batch of 64 samples has about 1 800 result files; leave ample room.
MAX_EXPORT_FILES = 8192
REQUIRED_RESULTS = {"classification.tsv", "reads.jsonl", "summary.json", "report/results.sqlite",
                    "report/summary.json", "report/report.html", "report/objects.tsv",
                    "report/objects.csv", "report/taxa.tsv"}
# a job of an analysis in turns whose Linux copy was deleted after the window's copy was verified
RELEASED_COPY_MESSAGE = ("The window's copy of this analysis is missing or damaged, and its results were deleted from "
                         "Linux after that copy had been verified (an analysis in turns). Restore the folder "
                         "{folder} from a backup, or open the results saved to the chosen folder.")
# «Debug…»: the survey and the deletions of runtime/cleanup.py; an older runtime has neither
CLEANUP_UNSUPPORTED = ("This Linux runtime cannot show what analyses leave on its disk; update MetaPool to use "
                       "«Debug…»")
CLEANUP_KINDS = {"unfinished", "running", "finished", "released", "leftover", "kept"}
# a deletion goes to the worker in parts of this many jobs: each part is well inside the worker's limit (1000)
# and its answer inside the bounded protocol (a whole group may hold more)
CLEANUP_PART = 500
DISK_COUNTS = ("windows_free", "writable", "linux_free", "linux_used", "disk_bytes", "compactable")


def _count(value, optional=False) -> bool:
    return (optional and value is None) or (type(value) is int and value >= 0)


def _text(value, limit=4096) -> bool:
    return value is None or isinstance(value, str) and len(value) <= limit


def _valid_disk(disk) -> bool:
    """The Linux disk as the worker describes it (wsl_worker._disk_facts): every number one the window can
    show."""
    return (isinstance(disk, dict) and all(_count(disk.get(key), True) for key in DISK_COUNTS)
            and _text(disk.get("drive"), 24) and _text(disk.get("disk_file")))


def _valid_survey_item(item) -> bool:
    spec = item.get("spec", {}) if isinstance(item, dict) else None
    profile = spec.get("profile") if isinstance(spec, dict) else None
    return (isinstance(item, dict) and item.get("kind") in CLEANUP_KINDS and _count(item.get("bytes"))
            and _count(item.get("results_bytes"), True) and _count(item.get("samples"), True)
            and all(_text(item.get(key), 4096) for key in ("state", "note", "error", "created_at"))
            and isinstance(spec, dict) and _text(spec.get("mode"), 64)
            and (profile is None or isinstance(profile, dict) and _text(profile.get("mode"), 64)))


def _valid_runtime(runtime) -> bool:
    return (isinstance(runtime, dict) and _count(runtime.get("number")) and _count(runtime.get("bytes"))
            and _count(runtime.get("unfinished"), True) and _count(runtime.get("finished"), True)
            and isinstance(runtime.get("in_use"), bool) and isinstance(runtime.get("newer", False), bool)
            and isinstance(runtime.get("databases", []), list)
            and all(isinstance(name, str) and len(name) <= 200 for name in runtime.get("databases", [])))
# a turn of an analysis in turns kept only in the folder it was saved to: the window's copy
# was deleted once that folder had been checked against the job's certificate. Its record (the
# window's receipt, the job's manifest and state) stays in work/wsl-client/<runtime>/moved/<run id>.
MOVED = "moved"
MOVED_COPY_MESSAGE = ("The results of this analysis are kept only in the folder {folder}, where they were saved and "
                      "checked (an analysis in turns); neither the window nor Linux keeps a copy. That folder cannot "
                      "be read as it was saved: {reason}. Connect the drive that holds it, or restore the folder "
                      "from a backup, then press “Refresh”.")


class WslClientError(JobError):
    pass


class InputsChanged(WslClientError):
    """Samples of a turn whose files differ from what was counted when the turns were planned
    (their indices in the turn); nothing was created."""
    def __init__(self, samples):
        self.samples = list(samples)
        super().__init__("Input files changed after the analysis in turns was planned")


class WslStartupError(WslClientError):
    """A failed launch, never a replacement for a validated protocol response."""
    def __init__(self, code, config, diagnostic):
        self.code, self.diagnostic = code, diagnostic
        self.distribution, self.user = config["distribution"], config["user"]
        reasons = {
            "missing_user": 'The selected Linux user was not found. Choose an installed runtime version with “Linux version…”.',
            "missing_distribution": 'The selected Linux runtime is not installed. Choose an available runtime with “Linux version…”.',
            "environment_changed": 'The pinned Linux environment has changed. A new verified runtime version is needed; earlier jobs are kept.',
            "wsl_unavailable": 'WSL is unavailable. Check that it is installed and can start the selected Linux runtime.',
            "access_denied": 'Windows denied access to start it. Check that the selected WSL installation and its files are accessible.',
        }
        reason = reasons.get(code, "The runtime did not confirm that the worker started. Technical reason: " + diagnostic[-1000:])
        if native.is_native(self.distribution):
            super().__init__(f"MetaPool's worker did not start. {reason}")
            return
        super().__init__(f"Could not connect WSL “{self.distribution}”, user “{self.user}”. {reason}")


def startup_error(config, transport, error):
    """Interpret bounded launch diagnostics only after the channel has failed."""
    stdout = decode_wsl_output(bytes(getattr(transport, "stdout_tail", b"")))
    stderr = decode_wsl_output(bytes(getattr(transport, "stderr_tail", b"")))
    diagnostic = "\n".join(value for value in (str(error), stdout, stderr) if value)[-8192:]
    diagnostic = "".join(char for char in diagnostic if char.isprintable() or char in "\n\t")
    folded = diagnostic.casefold()
    if "pinned linux/python execution environment changed" in folded:
        code = "environment_changed"
    elif native.is_native(config["distribution"]):
        code = "startup_failed"         # the others name Windows, WSL and its accounts
    elif f"getpwnam({config['user']}) failed" in diagnostic or "wsl_e_user_not_found" in folded:
        code = "missing_user"
    elif "wsl_e_distro_not_found" in folded:
        code = "missing_distribution"
    elif isinstance(error, PermissionError) or getattr(error, "winerror", None) in (5, 4551):
        code = "access_denied"
    elif any(term in folded for term in ("hcs_e_hyperv_not_installed", "hcs_e_service_not_available",
                                         "wsl_e_wsl_optional_component_required", "wsl.exe is unavailable")):
        code = "wsl_unavailable"
    else:
        code = "startup_failed"
    return WslStartupError(code, config, diagnostic)


class RemoteWorkerError(WslClientError):
    def __init__(self, remote_type, message):
        super().__init__(f"{remote_type}: {message}")
        self.remote_type = remote_type


def _identifier(value, label="identifier"):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value):
        raise WslClientError("Invalid " + label)
    return value


def _sha(value, label):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise WslClientError("Invalid SHA-256 for " + label)
    return value


def _string(value, label):
    if not isinstance(value, str) or not value or len(value) > 4096 or any(c in value for c in "\0\r\n"):
        raise WslClientError("Invalid " + label)
    return value


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise WslClientError("Duplicate JSON field")
        value[key] = item
    return value


def _decode(line):
    if len(line) > MAX_MESSAGE_BYTES or not line.endswith(b"\n"):
        raise WslClientError("Worker frame is incomplete or exceeds 1 MiB")
    def invalid_constant(value):
        raise WslClientError("Non-finite JSON number")
    try:
        value = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_object,
                           parse_constant=invalid_constant)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise WslClientError("Worker returned invalid UTF-8 JSON") from error
    if (not isinstance(value, dict) or isinstance(value.get("protocol"), bool)
            or value.get("protocol") != PROTOCOL or value.get("type") not in {"response", "progress"}):
        raise WslClientError("Worker protocol or message type differs")
    _identifier(value.get("id"), "response id")
    return value


def load_worker_config(path):
    value = json.loads(io_path(path).read_text(encoding="utf-8"))
    required = {"schema_version", "distribution", "user", "linux_root", "python", "worker_module",
                "runtime_id", "runtime_fingerprint", "worker_manifest_sha256"}
    if (not isinstance(value, dict) or not required.issubset(value)
            or isinstance(value["schema_version"], bool) or value["schema_version"] != 1):
        raise WslClientError("Unsupported or incomplete WSL worker configuration")
    for name in ("distribution", "user", "linux_root", "python", "worker_module"):
        _string(value[name], name)
    on_this_linux = native.is_native(value["distribution"])
    if not re.fullmatch(r"root|uid[0-9]{1,10}" if on_this_linux else r"[a-z_][a-z0-9_-]{0,31}", value["user"]):
        raise WslClientError("Invalid Linux username")
    for name in ("linux_root", "python"):
        posix = PurePosixPath(value[name])
        if not posix.is_absolute() or ".." in posix.parts or str(posix) != value[name]:
            raise WslClientError("Worker paths must be canonical absolute Linux paths")
    if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", value["worker_module"]):
        raise WslClientError("Invalid Python worker module")
    _identifier(value["runtime_id"], "runtime id")
    _sha(value["runtime_fingerprint"], "runtime fingerprint")
    _sha(value["worker_manifest_sha256"], "worker manifest")
    if value.get("upstream_commit", COMMIT) != COMMIT:
        raise WslClientError("Configuration names another upstream commit")
    identity = value.get("identity")
    if identity is None:
        if on_this_linux or value["user"] != "root":
            raise WslClientError("A non-root worker requires a pinned Linux identity")
    else:
        uid = identity.get("uid") if isinstance(identity, dict) else None
        expected_home = "/root" if value["user"] == "root" else "/home/" + value["user"]
        if on_this_linux:
            # MetaPool's home is the folder chosen at installation; the account's name is its number
            try:
                expected_home = str(native.local_path(identity["home"]))
            except (KeyError, TypeError, ValueError) as error:
                raise WslClientError("Invalid pinned Linux identity") from error
            if value["user"] != native.account_name(uid):
                raise WslClientError("Invalid pinned Linux identity")
        if (not isinstance(identity, dict) or set(identity) != {"username", "uid", "home"}
                or identity.get("username") != value["user"] or identity.get("home") != expected_home
                or isinstance(uid, bool) or not isinstance(uid, int) or not 0 <= uid <= 2147483647
                or (uid == 0) != (value["user"] == "root")):
            raise WslClientError("Invalid pinned Linux identity")
        runtime = PurePosixPath(value["linux_root"])
        if (runtime.parent.as_posix() != expected_home
                or not re.fullmatch(r"metapool-wsl-runtime-[A-Za-z0-9][A-Za-z0-9_.-]*", runtime.name)):
            raise WslClientError("Worker version directory must be inside the pinned Linux home")
        if not PurePosixPath(value["python"]).is_relative_to(runtime):
            raise WslClientError("A new worker requires its pinned bundled Python")
    return value


@dataclass
class RequestHandle:
    request_id: str
    operation: str
    scope_id: str | None = None
    ready: threading.Event = field(default_factory=threading.Event)
    result: object = None
    error: Exception | None = None

    def wait(self, timeout=None):
        if not self.ready.wait(timeout):
            raise WslClientError("Worker response timeout; native operation completion is unconfirmed")
        if self.error is not None:
            raise self.error
        return self.result


class JsonLineTransport:
    """Full-duplex bounded control channel; progress cannot block responses."""
    def __init__(self, argv, *, on_progress=None, process_factory=subprocess.Popen, cwd=None):
        self.argv = list(argv)
        # on Linux the worker gets a session of its own: Ctrl+C in the terminal that opened the window must not
        # reach it; the window stops it by closing its input, as on Windows
        kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        self.process = process_factory(self.argv, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, shell=False, bufsize=0, **kwargs)
        self.on_progress = on_progress
        self._pending = {}
        self._guard = threading.Lock()
        self._write_guard = threading.Lock()
        self._closed = False
        self._closing = False
        self._shutdown = None
        self.error = None
        self.stderr_tail = bytearray()
        self.stdout_tail = bytearray()
        self.received_protocol_frame = False
        self._progress = queue.Queue(maxsize=128)
        self._reader = threading.Thread(target=self._read, name="wsl-control-reader", daemon=True)
        self._stderr = threading.Thread(target=self._read_stderr, name="wsl-stderr-reader", daemon=True)
        self._dispatcher = threading.Thread(target=self._dispatch_progress, name="wsl-progress-dispatch", daemon=True)
        self._reader.start()
        self._stderr.start()
        self._dispatcher.start()

    def _fail(self, error):
        with self._guard:
            if self.error is None:
                self.error = error
            self._closed = True
            pending, self._pending = self._pending, {}
        for handle in pending.values():
            handle.error = self.error
            handle.ready.set()
        try:
            self.process.stdin.close()
        except (OSError, ValueError):
            pass

    def _read_stderr(self):
        try:
            while block := self.process.stderr.read(4096):
                with self._guard:
                    self.stderr_tail.extend(block)
                    if len(self.stderr_tail) > MAX_MESSAGE_BYTES:
                        del self.stderr_tail[:-MAX_MESSAGE_BYTES]
        except (OSError, ValueError):
            pass

    def _dispatch_progress(self):
        while True:
            try:
                message = self._progress.get(timeout=0.2)
            except queue.Empty:
                if self._closed:
                    return
                continue
            try:
                if self.on_progress is not None:
                    self.on_progress(message)
            except Exception:
                # GUI callback failures do not turn native output into success
                # and must not starve cancel/final responses in the reader.
                pass
            finally:
                self._progress.task_done()

    def _read(self):
        try:
            while True:
                line = self.process.stdout.readline(MAX_MESSAGE_BYTES + 1)
                if not line:
                    with self._guard:
                        pending = bool(self._pending)
                    if pending or not self._closing:
                        raise WslClientError("WSL worker disconnected; completion is unconfirmed")
                    self._closed = True
                    return
                if not self.received_protocol_frame:
                    self.stdout_tail.extend(line)
                    del self.stdout_tail[:-MAX_MESSAGE_BYTES]
                message = _decode(line)
                self.received_protocol_frame = True
                self.stdout_tail.clear()
                with self._guard:
                    handle = self._pending.get(message["id"])
                if handle is None:
                    raise WslClientError("Worker response has an unknown or repeated request id")
                if message["type"] == "progress":
                    if handle.operation == "build_database":
                        if message.get("scope") != "database" or message.get("task_id") != handle.scope_id:
                            raise WslClientError("Database progress belongs to another task")
                    elif handle.operation == "execute":
                        if message.get("scope") == "database" or message.get("run_id") != handle.scope_id:
                            raise WslClientError("Analysis progress belongs to another job")
                    else:
                        raise WslClientError("Progress belongs to a non-active operation")
                    try:
                        self._progress.put_nowait(message)
                    except queue.Full:
                        # Progress is a compact view; durable state stays native.
                        try:
                            self._progress.get_nowait()
                            self._progress.task_done()
                        except queue.Empty:
                            pass
                        try:
                            self._progress.put_nowait(message)
                        except queue.Full:
                            pass
                    continue
                if type(message.get("ok")) is not bool:
                    raise WslClientError("Worker response lacks an explicit success status")
                if message["ok"]:
                    if not isinstance(message.get("result"), dict):
                        raise WslClientError("Worker result must be a JSON object")
                    handle.result = message["result"]
                else:
                    error = message.get("error")
                    if not isinstance(error, dict) or not isinstance(error.get("message"), str):
                        raise WslClientError("Malformed worker error")
                    remote_type = error.get("type", "WorkerError")
                    handle.error = (ProcessCancelled(error["message"]) if remote_type == "ProcessCancelled"
                                    else RemoteWorkerError(remote_type, error["message"]))
                with self._guard:
                    self._pending.pop(message["id"], None)
                handle.ready.set()
        except Exception as error:
            self._fail(error if isinstance(error, WslClientError) else WslClientError(str(error)))
            # Consume rejected startup output without ever treating later bytes
            # as protocol. In particular, Windows UTF-16 newlines may be split
            # by byte readline(). Keeping only a bounded tail avoids blocking
            # the child on a full pipe while close waits for its exit.
            if not self.received_protocol_frame:
                try:
                    while block := self.process.stdout.read(4096):
                        self.stdout_tail.extend(block)
                        del self.stdout_tail[:-MAX_MESSAGE_BYTES]
                except (OSError, ValueError):
                    pass

    def request(self, operation, arguments=None, *, wait=True, timeout=60):
        _identifier(operation, "operation")
        if arguments is not None and not isinstance(arguments, dict):
            raise WslClientError("Control arguments must be a JSON object")
        message = {"protocol": PROTOCOL, "id": uuid.uuid4().hex, "operation": operation,
                   "arguments": arguments or {}}
        try:
            raw = (json.dumps(message, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
        except (TypeError, ValueError, RecursionError) as error:
            raise WslClientError("Request is not finite JSON") from error
        if len(raw) > MAX_MESSAGE_BYTES:
            raise WslClientError("Control request exceeds 1 MiB")
        scope_id = message["arguments"].get("task_id" if operation == "build_database" else "run_id")
        handle = RequestHandle(message["id"], operation, scope_id)
        with self._guard:
            if self._closed or self._closing:
                raise self.error or WslClientError("Worker session is closed")
            if len(self._pending) >= 32:
                raise WslClientError("Too many outstanding worker requests")
            self._pending[handle.request_id] = handle
        try:
            with self._write_guard:
                remaining = memoryview(raw)
                while remaining:
                    written = self.process.stdin.write(remaining)
                    if not written:
                        raise OSError("Control pipe made no write progress")
                    remaining = remaining[written:]
                self.process.stdin.flush()
        except (OSError, ValueError) as error:
            self._fail(WslClientError("Cannot send control request: " + str(error)))
        if not wait:
            return handle
        try:
            return handle.wait(timeout)
        except WslClientError as error:
            if not handle.ready.is_set():
                self._fail(error)
            raise

    def close(self, timeout=20):
        if self._shutdown is not None:
            # Closing again (every window close attempt, a reconnect) repeats nothing.
            return self._shutdown
        # A worker that had already died (crash, OOM, wsl --shutdown) reported that
        # to its request; its exit code must not make the window unclosable.
        exited_before = self.process.poll() is not None
        self._closing = True
        try:
            self.process.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            code = self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            self._fail(WslClientError("Worker did not exit after EOF; native stop is unconfirmed"))
            # Killing only wsl.exe would not prove native process termination.
            raise self.error from error
        self._closed = True
        self._reader.join(timeout=1)
        self._stderr.join(timeout=1)
        for stream in (self.process.stdout, self.process.stderr):
            try:
                stream.close()
            except (OSError, ValueError):
                pass
        self._shutdown = {"worker_exit_confirmed": True, "exit_code": code,
                          "shutdown_method": "already exited" if exited_before else "stdin EOF"}
        if code != 0 and not exited_before:
            raise WslClientError(f"Worker shutdown returned {code}; inspect the preserved stderr")
        return self._shutdown


def _relative_path(value):
    if (not isinstance(value, str) or not value or "\\" in value or ":" in value
            or any(char in value for char in "\0\r\n")):
        raise WslClientError("Invalid export artifact name")
    parsed = PurePosixPath(value)
    if parsed.is_absolute() or ".." in parsed.parts or str(parsed) != value:
        raise WslClientError("Export artifact escapes its result bundle")
    return value


def _reject_path_redirects(path):
    # Normalize I/O spelling before querying either a long leaf or its parents.
    # Resolving first would conceal a root junction behind its resolved target.
    path = io_path(path)
    for candidate in (path, *path.parents):
        if candidate.is_symlink() or getattr(candidate, "is_junction", lambda: False)():
            raise WslClientError("Windows export cache contains a symbolic link or junction")


def verify_result_bundle(root, receipt, *, run_id, runtime_id, linux_root,
                         runtime_fingerprint=None, worker_manifest_sha256=None):
    """Independently check transferred bytes and the original native certificate."""
    _reject_path_redirects(root)
    root = io_path(root).resolve()
    _identifier(run_id, "run id")
    if (not isinstance(receipt, dict) or receipt.get("schema_version") != 1
            or receipt.get("run_id") != run_id or receipt.get("runtime_id") != runtime_id):
        raise WslClientError("Export receipt belongs to another job or runtime")
    if "inventory" not in receipt:
        # Compact receipt (compact_export_v1): the inventory is read from the
        # transferred receipt file, pinned by the hash the worker returned.
        _sha(receipt.get("receipt_sha256"), "export receipt")
        receipt_file = root / "export-receipt.json"
        if not receipt_file.is_file() or sha256_file(receipt_file) != receipt["receipt_sha256"]:
            raise WslClientError("Transferred export receipt hash differs")
        stored = json.loads(receipt_file.read_text(encoding="utf-8"))
        expected = {key: value for key, value in receipt.items() if key not in {"receipt_sha256", "inventory_count"}}
        if (not isinstance(stored, dict) or {key: value for key, value in stored.items() if key != "inventory"} != expected
                or not isinstance(stored.get("inventory"), dict) or len(stored["inventory"]) != receipt.get("inventory_count")):
            raise WslClientError("Compact export receipt differs from the transferred receipt")
        receipt = dict(expected, inventory=stored["inventory"], receipt_sha256=receipt["receipt_sha256"])
    inventory = receipt.get("inventory")
    if not isinstance(inventory, dict) or not 1 <= len(inventory) <= MAX_EXPORT_FILES:
        raise WslClientError("Export inventory is empty or outside the bounded protocol")
    if not ({"manifest.json", "state.json", "results/completion.json"}
            | {"results/" + name for name in REQUIRED_RESULTS}).issubset(inventory):
        raise WslClientError("Export inventory lacks required final artifacts")
    actual = set()
    for path in root.rglob("*"):
        if (path.is_symlink() or getattr(path, "is_junction", lambda: False)()
                or not path.resolve().is_relative_to(root)):
            raise WslClientError("Transferred artifacts contain a symbolic link or escaped path")
        if path.is_file():
            actual.add(path.relative_to(root).as_posix())
    if actual != set(inventory) | {"export-receipt.json"}:
        raise WslClientError("Transferred file coverage differs from the exact export inventory")
    for relative, pin in inventory.items():
        path = contained_path(root, _relative_path(relative))
        if (not isinstance(pin, dict) or set(pin) != {"sha256", "size_bytes"}
                or type(pin["size_bytes"]) is not int or pin["size_bytes"] < 0):
            raise WslClientError("Invalid exported artifact pin")
        _sha(pin["sha256"], relative)
        if not path.is_file() or path.stat().st_size != pin["size_bytes"] or sha256_file(path) != pin["sha256"]:
            raise WslClientError("Transferred artifact changed: " + relative)
    _sha(receipt.get("receipt_sha256"), "export receipt")
    if sha256_file(root / "export-receipt.json") != receipt["receipt_sha256"]:
        raise WslClientError("Transferred export receipt hash differs")
    local_receipt = json.loads((root / "export-receipt.json").read_text(encoding="utf-8"))
    if local_receipt != {key: value for key, value in receipt.items() if key != "receipt_sha256"}:
        raise WslClientError("RPC receipt differs from the transferred receipt")
    details = _verify_completed(receipt, inventory, lambda relative: json.loads(
                                    contained_path(root, relative).read_text(encoding="utf-8")),
                                run_id=run_id, runtime_id=runtime_id, linux_root=linux_root,
                                runtime_fingerprint=runtime_fingerprint, worker_manifest_sha256=worker_manifest_sha256)
    return dict(details, receipt_sha256=receipt["receipt_sha256"])


def _verify_completed(receipt, inventory, read, *, run_id, runtime_id, linux_root,
                      runtime_fingerprint=None, worker_manifest_sha256=None):
    """The job behind a copy of its results (the window's, or the folder they were kept in):
    completed, of this runtime, its certificate pinning exactly the files of the inventory, its
    reports of this very classification. `read(relative)`: the JSON of a file of the copy by its
    name in the inventory, whose bytes the caller has checked against the inventory."""
    manifest = read("manifest.json")
    state = receipt.get("state")
    transferred_state = read("state.json")
    certificate = read("results/completion.json")
    if (not isinstance(state, dict) or state.get("run_id") != run_id or state.get("state") != "completed"
            or manifest.get("run_id") != run_id or manifest.get("engine", {}).get("upstream_commit") != COMMIT
            or transferred_state.get("run_id") != run_id or transferred_state.get("state") != "completed"
            or certificate.get("schema_version") != 1 or not REQUIRED_RESULTS.issubset(certificate.get("files", {}))):
        raise WslClientError("Transferred result is not a completed audited job")
    context = manifest.get("execution_context", {})
    if (context.get("backend") != "wsl-linux-v1" or context.get("runtime_id") != runtime_id
            or runtime_fingerprint is not None and context.get("fingerprint") != runtime_fingerprint
            or worker_manifest_sha256 is not None and context.get("worker_manifest_sha256") != worker_manifest_sha256):
        raise WslClientError("Completed job belongs to another pinned execution environment")
    if (receipt.get("manifest_sha256") != inventory["manifest.json"]["sha256"]
            or certificate.get("manifest_sha256") != receipt["manifest_sha256"]
            or receipt.get("completion_sha256") != inventory["results/completion.json"]["sha256"]):
        raise WslClientError("Completion certificate/configuration identity differs")
    native_classification = PurePosixPath(receipt.get("classification_path", ""))
    native_root = PurePosixPath(linux_root)
    if (not native_classification.is_absolute() or ".." in native_classification.parts
            or not native_classification.is_relative_to(native_root)
            or native_classification.name != "classification.tsv"
            or state.get("result_path") != str(native_classification)):
        raise WslClientError("Native result location differs from its installed runtime")
    native_results = native_classification.parent
    for relative, pin in certificate["files"].items():
        _relative_path(relative)
        if (pin.get("path") != str(native_results / relative)
                or {"sha256": pin.get("sha256"), "size_bytes": pin.get("size_bytes")} != inventory.get("results/" + relative)):
            raise WslClientError("Native completion pins differ from transferred artifacts")
    if set(certificate["files"]) != {name.removeprefix("results/") for name in inventory
                                      if name.startswith("results/") and name != "results/completion.json"}:
        raise WslClientError("Completion certificate and export inventory have different result coverage")
    summary = read("results/summary.json")
    report = read("results/report/summary.json")
    if (summary.get("run_id") != run_id or report.get("result_sha256") != inventory["results/classification.tsv"]["sha256"]
            or report.get("metadata_sha256") != inventory["results/reads.jsonl"]["sha256"]):
        raise WslClientError("Report source identity differs from the final classification/mapping")
    return {"summary": summary, "report": report, "manifest": manifest, "native_state": state}


def _receipt_inventory(receipt, *, run_id, runtime_id):
    """The inventory of the window's whole receipt of a copy (its export-receipt.json), every
    name and pin checked as verify_result_bundle checks them; only the job's manifest, its state and
    its results (results/…) are in it."""
    if (not isinstance(receipt, dict) or receipt.get("schema_version") != 1
            or receipt.get("run_id") != run_id or receipt.get("runtime_id") != runtime_id):
        raise WslClientError("Export receipt belongs to another job or runtime")
    inventory = receipt.get("inventory")
    if not isinstance(inventory, dict) or not 1 <= len(inventory) <= MAX_EXPORT_FILES:
        raise WslClientError("Export inventory is empty or outside the bounded protocol")
    if not ({"manifest.json", "state.json", "results/completion.json"}
            | {"results/" + name for name in REQUIRED_RESULTS}).issubset(inventory):
        raise WslClientError("Export inventory lacks required final artifacts")
    for relative, pin in inventory.items():
        _relative_path(relative)
        if relative not in {"manifest.json", "state.json"} and not relative.startswith("results/"):
            raise WslClientError("Export inventory names a file outside the job's results")
        if (not isinstance(pin, dict) or set(pin) != {"sha256", "size_bytes"}
                or type(pin["size_bytes"]) is not int or pin["size_bytes"] < 0):
            raise WslClientError("Invalid exported artifact pin")
        _sha(pin["sha256"], relative)
    return inventory


def _pinned(path, pin) -> bytes:
    data = io_path(path).read_bytes()
    if len(data) != pin["size_bytes"] or hashlib.sha256(data).hexdigest() != pin["sha256"]:
        raise SavedCopyError("The saved copy differs from the job's certificate in the file " + Path(path).name)
    return data


def verify_moved_copy(record, *, run_id, runtime_id, linux_root, runtime_fingerprint=None,
                      worker_manifest_sha256=None, full=True, check=None, hold=None):
    """A turn of an analysis in turns kept only in the folder it was saved to.

    `record`: moved/<run id> in the window's cache — moved.json (the folder, the SHA-256 of the
    receipt), the window's receipt of its deleted copy, and the job's manifest and state as that
    copy held them. The folder must hold every result file of the receipt, equal to its pin
    (results/folder.verify_saved_folder; `full`: byte for byte, else by size — the JSON files the
    checks read are read whole either way), and the job behind it must pass the checks the
    window's copy passed (_verify_completed). `hold` (results/folder.HeldFiles): the folder's files
    stay open in it after they are read, for a deletion that follows. Returns what
    verify_result_bundle returns, and the folder."""
    _reject_path_redirects(record)
    record = io_path(record)
    _identifier(run_id, "run id")
    moved = json.loads((record / "moved.json").read_text(encoding="utf-8"))
    if (not isinstance(moved, dict) or moved.get("schema_version") != 1 or moved.get("run_id") != run_id
            or runtime_fingerprint is not None and moved.get("runtime_fingerprint") != runtime_fingerprint
            or not isinstance(moved.get("folder"), str) or not Path(moved["folder"]).is_absolute()):
        raise WslClientError("The record of results kept in their folder belongs to another job or runtime")
    _sha(moved.get("receipt_sha256"), "export receipt")
    if sha256_file(record / "export-receipt.json") != moved["receipt_sha256"]:
        raise WslClientError("The record of results kept in their folder was changed")
    receipt = json.loads((record / "export-receipt.json").read_text(encoding="utf-8"))
    inventory = _receipt_inventory(receipt, run_id=run_id, runtime_id=runtime_id)
    for name in ("manifest.json", "state.json"):
        try:
            _pinned(record / name, inventory[name])
        except (OSError, SavedCopyError) as error:
            raise WslClientError("The record of results kept in their folder was changed") from error
    folder = io_path(moved["folder"])
    verify_saved_folder(moved["folder"], inventory, full=full, check=check, hold=hold)   # named as the user knows it

    def read(relative):
        if relative in {"manifest.json", "state.json"}:
            return json.loads(_pinned(record / relative, inventory[relative]).decode("utf-8"))
        name = saved_name(relative.removeprefix("results/"))
        return json.loads(_pinned(folder.joinpath(*name.split("/")), inventory[relative]).decode("utf-8"))

    details = _verify_completed(receipt, inventory, read, run_id=run_id, runtime_id=runtime_id, linux_root=linux_root,
                                runtime_fingerprint=runtime_fingerprint, worker_manifest_sha256=worker_manifest_sha256)
    # A saved folder may hold files of the user's beside the results (its README, the run log, a chart),
    # so a `batch/samples.json` found there is read only when the job's own certificate pins it.
    return dict(details, receipt_sha256=moved["receipt_sha256"], folder=moved["folder"],
                batch_index="results/batch/samples.json" in inventory)


def _tree_bytes(path) -> int:
    total = 0
    for root, _, names in os.walk(path):
        for name in names:
            try:
                total += os.stat(os.path.join(root, name), follow_symlinks=False).st_size
            except OSError:
                continue
    return total


def _delete_tree(path) -> int:
    """`path` deleted, retried while OneDrive or a scanner briefly holds a file; returns the sizes of
    the files it no longer holds (not the size it had; the drive's free space is measured
    again wherever it decides anything). What is left stays a leftover of the move, deleted when the
    record is next read whole (_clean_moved_leftovers)."""
    before = _tree_bytes(path)
    try:
        with_lock_retry(lambda: shutil.rmtree(path))
    except OSError:
        pass
    return before - _tree_bytes(path)


def _named(folder, prefix) -> list:
    """The entries of `folder` named `prefix` and 32 hexadecimal digits, as a move names what it
    leaves (second review: never another job's whose name begins with this one's, such as
    «<run id>.moved-second»)."""
    pattern = re.compile(re.escape(prefix) + "[0-9a-f]{32}")
    try:
        return sorted(path for path in folder.iterdir() if pattern.fullmatch(path.name))
    except FileNotFoundError:
        return []


def _moved_leftovers(cache, run_id) -> list:
    """What a move stopped half-way leaves once the window's copy is gone: that copy renamed aside,
    its receipt, a record not published or replaced."""
    found = [path for path in [cache / "receipts" / (run_id + ".json")] if path.is_file()]
    found += _named(cache, "." + run_id + ".moved-")
    if (cache / MOVED).is_dir():
        found += _named(cache / MOVED, "." + run_id + ".partial-")
        found += _named(cache / MOVED, "." + run_id + ".stale-")
    return found


def _another_jobs(aside, run_id) -> bool:
    """A window copy put aside whose receipt names another job, or cannot be read, is kept."""
    try:
        receipt = json.loads((aside / "export-receipt.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False        # deleted in part already; its name is this job's
    except (OSError, ValueError):
        return True
    return not isinstance(receipt, dict) or receipt.get("run_id") != run_id


def _clean_moved_leftovers(cache, run_id) -> int:
    """The leftovers of a move deleted; returns the bytes freed. Called only when moved/<run id>
    holds the record of this job, its window copy no longer exists, and the saved folder has just
    been read whole and is held (never on a look at sizes alone)."""
    freed = 0
    for path in _moved_leftovers(cache, run_id):
        if path.is_file():
            try:
                path.unlink()
            except OSError:
                pass
        elif (path.is_dir() and not path.is_symlink() and not getattr(path, "is_junction", lambda: False)()
              and not (path.parent == cache and _another_jobs(path, run_id))):
            freed += _delete_tree(path)
    return freed


def _inside(path, root) -> bool:
    """`path` is `root` or lies in it — by the resolved names, and by the identity (volume, file ID)
    of each folder above it: a second name of the same folder (a junction, a substituted or mapped
    drive) is found too."""
    resolved, top = io_path(path).resolve(), io_path(root).resolve()
    if resolved == top or resolved.is_relative_to(top):
        return True
    try:
        mark = os.stat(top)
    except OSError:
        return False
    if not mark.st_ino:
        return False
    for folder in (resolved, *resolved.parents):
        try:
            found = os.stat(folder)
        except OSError:
            continue
        if (found.st_dev, found.st_ino) == (mark.st_dev, mark.st_ino):
            return True
    return False


def move_window_copy(cache_root, run_id, folder, *, receipt_sha256, runtime_id, linux_root, runtime_fingerprint,
                     worker_manifest_sha256=None, check=None) -> dict:
    """Keep a finished turn of an analysis in turns only in the folder it was saved to, and
    delete the window's copy of it.

    Nothing is deleted until the saved folder has been read again — every file of the results —
    and found equal byte for byte to the job's certificate as the window's receipt of its copy pins
    it (`receipt_sha256`: of that copy's export-receipt.json, as the window verified it), and the
    record of the move (that receipt, the job's manifest and state, the folder) is published in
    moved/<run id>. Then the window's copy is renamed aside, its receipt removed and its files
    deleted. The saved files stay open from the moment each is read until that deletion is over
    (HeldFiles: on Windows nothing can change them meanwhile) and are found again unchanged just
    before the record is published and, renamed aside, just before the window's copy is deleted: on
    Linux nothing holds them, and a file changed until then gives the copy its name back. A folder
    among the window's copies is refused. Asked again after a stop it goes on: a copy already gone
    is checked in its folder, and what the move left is deleted. Returns {"folder", "freed_bytes"}:
    the sizes of the files deleted."""
    check = check or (lambda: None)
    _identifier(run_id, "run id")
    cache = io_path(cache_root)
    _reject_path_redirects(cache)
    bundle, record = cache / run_id, cache / MOVED / run_id
    _reject_path_redirects(bundle)
    pins = dict(run_id=run_id, runtime_id=runtime_id, linux_root=linux_root, runtime_fingerprint=runtime_fingerprint,
                worker_manifest_sha256=worker_manifest_sha256)
    target = public_path(io_path(folder).resolve(strict=True))
    if _inside(target, cache):
        # a folder among the window's copies would be deleted with the copy it replaces, or its leftovers
        raise WslClientError("The saved folder is inside the window's own copies of results; nothing was deleted")
    with HeldFiles() as hold:
        if not bundle.exists():
            # moved before, stopped before its turn said so: checked in its folder, whole
            details = verify_moved_copy(record, full=True, check=check, hold=hold, **pins)
            if io_path(details["folder"]).resolve() != io_path(target).resolve():
                raise WslClientError("The results of this analysis are kept in another folder: " + details["folder"])
            check()             # a Stop as the last file was read
            hold.recheck()
            return {"folder": details["folder"], "freed_bytes": _clean_moved_leftovers(cache, run_id)}
        _sha(receipt_sha256, "export receipt")
        if sha256_file(bundle / "export-receipt.json") != receipt_sha256:
            raise WslClientError("The window's copy differs from its verified receipt; nothing was deleted")
        (cache / MOVED).mkdir(exist_ok=True)
        _reject_path_redirects(cache / MOVED)
        staging = staging_directory(cache / MOVED, "." + run_id + ".partial-")
        try:
            for name in ("export-receipt.json", "manifest.json", "state.json"):
                with open(bundle / name, "rb") as source, open(staging / name, "xb") as copy:
                    shutil.copyfileobj(source, copy)
                    copy.flush()
                    os.fsync(copy.fileno())     # on the disk before the window's copy goes
            atomic_json(staging / "moved.json", {"schema_version": 1, "run_id": run_id, "folder": str(target),
                                                  "receipt_sha256": receipt_sha256,
                                                  "runtime_fingerprint": runtime_fingerprint,
                                                  "moved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
            # the long part: every file of the results read again from the saved folder (Stop works),
            # each held open from then on
            verify_moved_copy(staging, full=True, check=check, hold=hold, **pins)
            check()
            settle_names(target)
            hold.recheck()      # every file the same as when it was read
            if record.exists() or record.is_symlink():
                # an earlier move to another folder, stopped while the window's copy was still here
                _reject_path_redirects(record)
                stale = cache / MOVED / ("." + run_id + ".stale-" + secrets.token_hex(16))
                with_lock_retry(lambda: os.rename(record, stale))
                shutil.rmtree(stale, ignore_errors=True)
            publish_directory(staging, record)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        # from here the folder holds the results: the window's copy is no longer the window's
        aside = cache / ("." + run_id + ".moved-" + secrets.token_hex(16))
        with_lock_retry(lambda: os.rename(bundle, aside))
        try:
            hold.recheck()
        except SavedCopyError:
            with_lock_retry(lambda: os.rename(aside, bundle))       # the window's again; beside it a record counts for nothing
            shutil.rmtree(record, ignore_errors=True)
            raise
        try:
            (cache / "receipts" / (run_id + ".json")).unlink(missing_ok=True)
        except OSError:
            pass        # a leftover, deleted when the record is next read whole
        return {"folder": str(target), "freed_bytes": _delete_tree(aside)}


class WslJobController:
    """JobController-shaped Windows facade; one owned persistent native worker."""
    is_wsl = True

    def __init__(self, project_root, on_progress=None, *, config_path=None, on_package_progress=None,
                 transport_factory=JsonLineTransport, path_mapper=None):
        self.project_root = public_path(io_path(project_root).resolve())
        self.config_path = public_path(config_path) if config_path is not None else self.project_root / "wsl-worker.json"
        self.config = load_worker_config(self.config_path)
        self.on_progress = on_progress
        self.on_package_progress = on_package_progress
        self.transport_factory, self.path_mapper = transport_factory, path_mapper
        self.cache_root = io_path(self.project_root / "work/wsl-client" / self.config["runtime_id"])
        self.claims = claims_of(self.project_root)
        self.catalog_cache = {"engines": {}, "databases": {}}
        self._records, self._views, self._local_failures = {}, {}, {}
        self._invalid_mirrors = set()
        self._transport = None
        self._hello = None
        self._connect_guard = threading.Lock()
        self._cache_guard = threading.Lock()
        self._execute_guard = threading.Lock()
        self._active_run = None
        self._active_task = None
        self._active_kind = None
        self.cached_build = None
        self._cancel_requested = threading.Event()
        self._cancel_handle = None
        self._export_session = None

    @property
    def on_this_linux(self) -> bool:
        """The worker is on this computer's own Linux, not in a WSL system (platform/native.py)."""
        return native.is_native(self.config["distribution"])

    def _prefix(self):
        if self.on_this_linux:
            if not sys.platform.startswith("linux"):
                raise WslClientError("This MetaPool configuration is for Linux itself, not for WSL")
            return []
        executable = shutil.which("wsl.exe")
        if executable is None:
            raise WslClientError("wsl.exe is unavailable for this Windows process user")
        return [executable, "--distribution", self.config["distribution"], "--user", self.config["user"], "--exec"]

    def connect(self):
        with self._connect_guard:
            if self._hello is not None:
                if self._transport.error is not None:
                    raise self._transport.error
                return copy.deepcopy(self._hello)
            try:
                # the packages, the runtimes and the record of verified files lie in MetaPool's home
                # and whatever language and encoding this account uses, the worker speaks UTF-8, as in WSL
                home = ["HOME=" + self.config["identity"]["home"], "PYTHONUTF8=1"] if self.on_this_linux else []
                argv = [*self._prefix(), "/usr/bin/env", *home, "PYTHONPATH=" + self.config["linux_root"] + "/src",
                        self.config["python"], "-m", self.config["worker_module"], "--root", self.config["linux_root"],
                        "--manifest-sha256", self.config["worker_manifest_sha256"]]
                self._transport = self.transport_factory(argv, on_progress=self._progress_message)
                hello = self._transport.request("hello", {}, timeout=60)
                expected = {"protocol_version": PROTOCOL, "runtime_id": self.config["runtime_id"],
                            "fingerprint": self.config["runtime_fingerprint"], "upstream_commit": COMMIT,
                            "worker_manifest_sha256": self.config["worker_manifest_sha256"],
                            "distribution": self.config["distribution"], "linux_root": self.config["linux_root"]}
                if any(hello.get(key) != value for key, value in expected.items()):
                    raise WslClientError("Actual WSL worker/runtime identity differs from the selected configuration")
                uid = hello.get("user")
                if isinstance(uid, bool) or not isinstance(uid, int):
                    raise WslClientError("Worker Linux UID is missing or invalid")
                if self.config["user"] == "root" and uid != 0:
                    raise WslClientError("Worker started as another Linux user")
                if "identity" in self.config:
                    actual_identity = hello.get("identity")
                    if (not isinstance(actual_identity, dict)
                            or type(actual_identity.get("uid")) is not int
                            or actual_identity != self.config["identity"]
                            or uid != self.config["identity"]["uid"]):
                        raise WslClientError("Actual Linux username, UID or home differs from the pinned identity")
                capabilities = hello.get("capabilities", [])
                if not isinstance(capabilities, list) or any(not isinstance(item, str) for item in capabilities):
                    raise WslClientError("Worker capabilities must be an explicit list")
                if "build_database_v1" in capabilities:
                    _identifier(hello.get("database_builder_build_id"), "pinned database builder")
                if "greedy_replay_v1" in capabilities:
                    if hello.get("greedy_replay_build_id") in REMOVED_GREEDY_BUILDS:
                        # An older runtime with a Greedy build no longer used: it still
                        # connects, but Greedy over parts is not offered for it.
                        hello = dict(hello, capabilities=[item for item in capabilities
                                                          if item != "greedy_replay_v1"])
                    elif (hello.get("greedy_replay_build_id") not in GREEDY_FRONTIER_BUILDS
                            or hello["greedy_replay_build_id"] not in hello.get("engine_build_ids", [])):
                        raise WslClientError("Worker Greedy capability lacks the pinned native frontier build")
                if "bounded_export_cache_v1" in capabilities:
                    self._register_export_cache(_sha(hello.get("export_channel_nonce"), "export channel nonce"))
                self._hello = hello
            except Exception as error:
                transport = self._transport
                try:
                    if transport is not None:
                        transport.close()
                except WslClientError:
                    pass
                self._write_stderr_log()
                self._clear_export_session()
                self._transport = None
                if transport is None or getattr(transport, "received_protocol_frame", True) is False:
                    raise startup_error(self.config, transport, error) from error
                raise
        return copy.deepcopy(self._hello)

    @staticmethod
    def _reject_redirects(path):
        _reject_path_redirects(path)

    def _register_export_cache(self, channel_nonce):
        # connect owns its lock: use the existing transport directly, never
        # _rpc (which would recursively try to connect and deadlock).
        self._reject_redirects(self.cache_root)
        self.cache_root.mkdir(parents=True, exist_ok=True)
        self._reject_redirects(self.cache_root)
        cache = self._map_path(self.cache_root)
        suffix = ("work", "wsl-client", self.config["runtime_id"])
        if PurePosixPath(cache).parts[-3:] != suffix or PurePosixPath(cache).as_posix() != cache:
            raise WslClientError("Mapped export cache differs from its private runtime directory")
        arguments = {"cache_root": cache, "nonce": secrets.token_hex(32), "channel_nonce": channel_nonce,
                     "runtime_id": self.config["runtime_id"],
                     "runtime_fingerprint": self.config["runtime_fingerprint"],
                     "worker_manifest_sha256": self.config["worker_manifest_sha256"], "linux_root": self.config["linux_root"]}
        payload = dict(schema_version=1, **arguments)
        marker_bytes = (json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        arguments["marker_sha256"] = hashlib.sha256(marker_bytes).hexdigest()
        marker = self.cache_root / (".metapool-export-session-" + arguments["nonce"] + ".json")
        with marker.open("xb") as stream:
            stream.write(marker_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        self._export_session = {"marker": marker, "bytes": marker_bytes, "arguments": arguments}
        receipt = self._transport.request("register_export_cache", arguments, timeout=60)
        expected = {name: arguments[name] for name in ("cache_root", "runtime_id", "nonce", "marker_sha256")}
        if receipt != expected:
            raise WslClientError("Worker export registration receipt differs from the selected cache session")

    def _clear_export_session(self):
        session, self._export_session = self._export_session, None
        if session is None:
            return
        marker = session["marker"]
        try:
            self._reject_redirects(marker)
            expected = session["bytes"]
            if marker.is_file() and marker.stat().st_size == len(expected):
                with marker.open("rb") as stream:
                    owned = stream.read(len(expected) + 1) == expected
                if owned:
                    marker.unlink()
        except (OSError, WslClientError):
            # Never remove someone else's changed marker or alias. A leftover
            # random marker cannot authenticate a later worker channel.
            pass

    def _rpc(self, operation, arguments=None, *, timeout=60):
        self.connect()
        return self._transport.request(operation, arguments or {}, timeout=timeout)

    def _map_path(self, path):
        path = public_path(io_path(path).resolve())
        if self.on_this_linux:
            try:
                return str(native.local_path(str(path)))
            except ValueError as error:
                raise WslClientError(str(error)) from error
        if self.path_mapper is not None:
            result = self.path_mapper(path)
        else:
            argv = [*self._prefix(), "/usr/bin/wslpath", "-a", "-u", str(path)]
            options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
            process = subprocess.run(argv, capture_output=True, shell=False, timeout=30, **options)
            if process.returncode:
                raise WslClientError("Cannot map the selected local Windows path into the explicit WSL distro")
            result = decode_wsl_output(process.stdout).rstrip("\r\n")
        _string(result, "mapped Windows path")
        if not re.match(r"^/mnt/[a-z]/", result) or ".." in PurePosixPath(result).parts:
            raise WslClientError("MetaPool accepts mapped local Windows drives only")
        return result

    def _input_pin(self, value):
        path = io_path(value).resolve(strict=True)
        if not path.is_file():
            raise WslClientError("Selected input is not a file")
        # Stop works while large inputs are hashed on Windows.
        check = lambda: self._check_cancelled("create")  # noqa: E731  no operation runs yet: say what stopped
        size, digest = path.stat().st_size, sha256_file(path, check=check)
        mapped = self._map_path(path)
        if path.stat().st_size != size or sha256_file(path, check=check) != digest:
            raise WslClientError("Selected input changed while mapping it to WSL")
        return {"path": mapped, "sha256": digest, "size_bytes": size, "origin": str(public_path(path))}

    def catalog(self):
        self.connect()
        paginated = "catalog_pagination_v1" in self._hello.get("capabilities", [])
        arguments, combined, seen_ids, cursors = ({"limit": 10} if paginated else {}), None, set(), set()
        while True:
            value = self._rpc("catalog", arguments)
            if not isinstance(value.get("engines"), dict) or not isinstance(value.get("databases"), dict):
                raise WslClientError("Malformed native catalogue")
            if combined is None:
                combined = {"engines": value["engines"], "databases": {}}
                # Packages the worker refused to list (never selectable), with the reason.
                damaged = value.get("damaged", [])
                combined["damaged"] = [{"db_id": str(entry.get("db_id", ""))[:128], "error": str(entry.get("error", ""))[:300]}
                                       for entry in damaged if isinstance(entry, dict)][:20] if isinstance(damaged, list) else []
            elif combined["engines"] != value["engines"]:
                raise WslClientError("Pinned engine catalogue changed across pages")
            page = value["databases"]
            for root, database in page.items():
                if not isinstance(database, dict):
                    raise WslClientError("Malformed native database catalogue entry")
                db_id = _identifier(database.get("db_id"), "catalogue database id")
                if root in combined["databases"] or db_id in seen_ids:
                    raise WslClientError("Native catalogue repeats a database across pages")
                seen_ids.add(db_id)
                combined["databases"][root] = database
            if not paginated:
                break
            if "next_cursor" not in value or len(page) > 10:
                raise WslClientError("Malformed native catalogue page")
            cursor = value["next_cursor"]
            if cursor is None:
                break
            _identifier(cursor, "catalogue cursor")
            if not page or cursor != list(page.values())[-1]["db_id"] or cursor in cursors:
                raise WslClientError("Native catalogue cursor stalled or differs from its page")
            cursors.add(cursor)
            arguments = {"limit": 10, "cursor": cursor}
        self.catalog_cache = copy.deepcopy(combined)
        return copy.deepcopy(combined)

    def install_demo(self, kind="monolithic"):
        value = self._rpc("install_tiny", {"kind": kind}, timeout=None)
        database = _string(value.get("database_root"), "native database root")
        self.catalog()
        if database not in self.catalog_cache["databases"]:
            raise WslClientError("Installed tiny database is absent from the native catalogue")
        return database

    def inspect_build(self, build_id, execution="monolithic", search_mode="mem"):
        if execution == "greedy_replay":
            self.connect()
            self._require_greedy_replay(build_id, search_mode)
        return self._rpc("inspect", {"build_id": build_id, "mode": execution, "search_mode": search_mode})

    @property
    def supports_database_build(self):
        # Called from Tk after background connect; never performs an RPC.
        return self._hello is not None and "build_database_v1" in self._hello.get("capabilities", [])

    @property
    def pinned_builds(self):
        """Builds the runtime pins for its roles (upstream, greedy); no RPC."""
        hello = self._hello or {}
        return {role: build for role, build in (("upstream", hello.get("database_builder_build_id")),
                                                ("greedy", hello.get("greedy_replay_build_id"))) if build}

    @property
    def supports_greedy_replay(self):
        # Old immutable runtimes remain usable for their existing modes.
        return self._hello is not None and "greedy_replay_v1" in self._hello.get("capabilities", [])

    def _require_greedy_replay(self, build_id, search_mode):
        if not self.supports_greedy_replay:
            raise WslClientError("Selected WSL runtime does not provide greedy_replay_v1; select a compatible version")
        if search_mode != "greedy":
            raise WslClientError("Greedy replay requires the Greedy search profile")
        if build_id != self._hello.get("greedy_replay_build_id"):
            raise WslClientError("Greedy replay requires the pinned native frontier build; no ordinary substitution is allowed")

    def build_record(self):
        with self._cache_guard:
            return copy.deepcopy(self.cached_build)

    def _build_record(self, **fields):
        with self._cache_guard:
            if fields.get("task_id") is not None and (self.cached_build or {}).get("task_id") != fields["task_id"]:
                self.cached_build = dict(fields)
            else:
                self.cached_build = dict(self.cached_build or {}, **fields)

    def build_database(self, prepared_fasta, nodes, db_id, part_count, threads=1,
                       names=None, memory_budget_mb=1024, *, cancel_event=None):
        """Build a new native version from unchanged Windows-selected sources."""
        _identifier(db_id, "database id")
        for name, value, lower, upper in (("part_count", part_count, 1, 256), ("threads", threads, 1, 2**31 - 1),
                                          ("memory_budget_mb", memory_budget_mb, 128, 2**31 - 1)):
            if type(value) is not int or not lower <= value <= upper:
                raise WslClientError(f"{name} must be an integer between {lower} and {upper}")
        if not self._execute_guard.acquire(blocking=False):
            raise WslClientError("This WSL client already owns an active analysis or database build")
        task_id = uuid.uuid4().hex
        self._active_task, self._active_kind = task_id, "build_database"
        self._cancel_requested.clear()
        self._build_record(task_id=task_id, db_id=db_id, state="running", completed_parts=0,
                           total_parts=part_count, database_root=None, error=None, cancel_too_late=False)
        try:
            self.connect()
            if not self.supports_database_build:
                raise WslClientError("Selected WSL runtime does not provide build_database_v1; select a compatible version")
            def check_start_cancelled():
                if cancel_event is not None and cancel_event.is_set():
                    self._cancel_requested.set()
                self._check_cancelled()
            check_start_cancelled()
            sources = {"prepared_fasta": self._input_pin(prepared_fasta), "nodes": self._input_pin(nodes),
                       "names": self._input_pin(names) if names is not None else None}
            check_start_cancelled()
            handle = self._transport.request("build_database", {"task_id": task_id, "db_id": db_id, "sources": sources,
                                                               "part_count": part_count, "threads": threads,
                                                               "memory_budget_mb": memory_budget_mb}, wait=False)
            # A Stop can be queued immediately before this build request. Send
            # it again after enqueueing so the worker has the correct scope.
            if self._cancel_requested.is_set() or cancel_event is not None and cancel_event.is_set():
                self.cancel()
            value = handle.wait()
            # A successful response follows atomic native publication. A late
            # stop request cannot revoke that valid immutable package; verify
            # its complete identity before accepting success below.
            self._check_input_receipts(sources, value.get("source_receipts"),
                                       keys=("prepared_fasta", "nodes", "names"))
            database_root = self.config["linux_root"] + "/databases/" + db_id
            if (value.get("task_id") != task_id or value.get("database_id") != db_id
                    or value.get("database_root") != database_root):
                raise WslClientError("Builder returned another task or native database version")
            _sha(value.get("manifest_sha256"), "new database manifest")
            catalogue = self.catalog()
            database = catalogue["databases"].get(database_root)
            builder_id = self._hello.get("database_builder_build_id")
            engine = catalogue["engines"].get(builder_id, {})
            _sha(engine.get("manifest_sha256"), "pinned upstream builder manifest")
            context = value.get("execution_context")
            if (not isinstance(database, dict) or database.get("ready") is not True
                    or database.get("db_id") != db_id or len(database.get("parts", [])) != part_count
                    or database.get("manifest_sha256") != value["manifest_sha256"]
                    or database.get("provenance", {}).get("input_receipts") != value["source_receipts"]
                    or database.get("provenance", {}).get("source_sha256") != sources["prepared_fasta"]["sha256"]
                    or database.get("taxonomy", {}).get("sha256") != sources["nodes"]["sha256"]
                    or database.get("execution_context") != context
                    or not isinstance(context, dict) or context.get("backend") != "wsl-linux-v1"
                    or context.get("runtime_id") != self.config["runtime_id"]
                    or context.get("fingerprint") != self.config["runtime_fingerprint"]
                    or context.get("worker_manifest_sha256") != self.config["worker_manifest_sha256"]
                    or engine.get("build_kind") != "upstream" or engine.get("upstream_commit") != COMMIT
                    or database.get("builder", {}).get("build_id") != builder_id
                    or database.get("builder", {}).get("manifest_sha256") != engine.get("manifest_sha256")):
                raise WslClientError("Published native database identity, source pins or builder differs")
            if ((sources["names"] is None and database.get("names") is not None)
                    or sources["names"] is not None and database.get("names", {}).get("sha256") != sources["names"]["sha256"]):
                raise WslClientError("Published taxonomy names differ from the selected source")
            self._build_record(state="completed", completed_parts=part_count, database_root=database_root,
                               manifest_sha256=value["manifest_sha256"], source_receipts=value["source_receipts"],
                               cancel_too_late=self._cancel_requested.is_set())
            return database_root
        except Exception as error:
            self._build_record(state="cancelled" if isinstance(error, ProcessCancelled) else "failed",
                               error=str(error), database_root=None)
            raise
        finally:
            self._active_task = self._active_kind = None
            self._execute_guard.release()

    def _long_rpc(self, operation, arguments):
        """A long request (inputs copied, database checked, result copied): with a
        task id, Stop reaches it while it runs."""
        self.connect()
        if "cancellable_requests_v1" not in self._hello.get("capabilities", []):
            return self._rpc(operation, arguments, timeout=None)
        task_id = uuid.uuid4().hex
        previous = (self._active_task, self._active_kind)
        self._active_task, self._active_kind = task_id, operation
        try:
            return self._rpc(operation, dict(arguments, task_id=task_id), timeout=None)
        except ProcessCancelled:        # Linux says «Request was cancelled»: here, what was stopped and what is kept
            if operation in ("preflight", "create", "export_results"):
                self._check_cancelled(operation)
            raise
        finally:
            self._active_task, self._active_kind = previous

    def _spec(self, spec):
        if not isinstance(spec, JobSpec) or spec.mode not in {"monolithic", "mem_replay", "greedy_replay"}:
            raise WslClientError("MetaPool supports monolithic, MEM replay and Greedy replay")
        if spec.mode == "mem_replay" and spec.profile.mode != "mem":
            raise WslClientError("MEM replay requires the MEM search profile")
        if spec.mode == "greedy_replay":
            self.connect()
            self._require_greedy_replay(spec.engine_build_id, spec.profile.mode)
        if not self.catalog_cache["databases"]:
            self.catalog()
        database_root = str(spec.database_root)
        database = self.catalog_cache["databases"].get(database_root)
        if database is None:
            raise WslClientError("Select a database from this Linux runtime catalogue")
        if spec.engine_build_id not in self.catalog_cache["engines"]:
            raise WslClientError("Selected engine is outside this installed Linux runtime")
        payload = {"engine_build_id": spec.engine_build_id, "database_id": database["db_id"],
                   "database_root": database_root, "input1": self._input_pin(spec.input1),
                   "input2": self._input_pin(spec.input2) if spec.input2 is not None else None,
                   "profile": asdict(spec.profile), "mode": spec.mode, "memory_budget_mb": spec.memory_budget_mb}
        if spec.extra_samples:
            self.connect()
            if "sample_batch_v1" not in self._hello.get("capabilities", []):
                raise WslClientError('This Linux runtime version does not support sample batches; choose a newer one')
            payload["samples"] = [{"input1": self._input_pin(first),
                                   "input2": self._input_pin(second) if second is not None else None}
                                  for first, second in spec.extra_samples]
            # Labels are the user's own file names, not worker import names.
            payload["sample_labels"] = list(spec.sample_labels) or [
                Path(sample["origin"]).name for sample in [payload["input1"]] + [s["input1"] for s in payload["samples"]]]
        return payload

    @classmethod
    def _check_input_receipts(cls, payload, receipts, *, keys=("input1", "input2")):
        if not isinstance(receipts, dict):
            raise WslClientError("Worker did not return immutable input import receipts")
        if "samples" in payload:
            samples = receipts.get("samples")
            if not isinstance(samples, list) or len(samples) != len(payload["samples"]):
                raise WslClientError("Worker did not import every sample of the batch")
            for selected, received in zip(payload["samples"], samples):
                cls._check_input_receipts(selected, received)
            receipts = {key: value for key, value in receipts.items() if key != "samples"}
        if set(receipts) != set(keys):
            raise WslClientError("Worker input receipt roles differ from the selected sources")
        for key in keys:
            expected, actual = payload.get(key), receipts.get(key)
            if expected is None:
                if actual is not None:
                    raise WslClientError("Worker changed paired/single input mode")
                continue
            if (not isinstance(actual, dict) or actual.get("sha256") != expected["sha256"]
                    or actual.get("size_bytes") != expected["size_bytes"] or actual.get("origin") != expected["origin"]
                    or actual.get("source_path") != expected["path"]):
                raise WslClientError("Native input import differs from the Windows-selected bytes")
            path = io_path(expected["origin"])
            if path.stat().st_size != expected["size_bytes"] or sha256_file(path) != expected["sha256"]:
                raise WslClientError("Original selected input changed during native import")

    def preflight(self, spec):
        self._cancel_requested.clear()
        payload = self._spec(spec)
        value = self._long_rpc("preflight", {"spec": payload})
        self._check_input_receipts(payload, value.get("input_receipts"))
        return value

    def compare_kaiju_out(self, run_id, path, sample=None):
        """This finished result against another Kaiju output, e.g. the monolith."""
        self.connect()
        if "kaiju_compare_v1" not in self._hello.get("capabilities", []):
            raise WslClientError("This Linux runtime cannot compare results; update MetaPool")
        self._cancel_requested.clear()
        arguments = {"run_id": _identifier(run_id, "run id"), "input": self._input_pin(path)}
        if sample is not None:
            arguments["sample"] = int(sample)
        value = self._long_rpc("compare_kaiju_out", arguments)
        if (not isinstance(value, dict) or not isinstance(value.get("reads"), dict)
                or not isinstance(value.get("ranks"), dict) or not isinstance(value.get("equal"), bool)):
            raise WslClientError("Malformed comparison report")
        return value

    def plan_turns(self, spec, output_drive=None, window_copy="kept"):
        """Counts the samples of `spec` in Linux and splits them into turns that fit the disk
        now (wsl_worker.plan_turns). Nothing is copied; the turns' own jobs pin their inputs.
        `window_copy`: "deleted" when the window deletes its copy of each turn once the saved
        one is verified — an older runtime counts that copy as staying, which only plans more turns."""
        self.connect()
        capabilities = self._hello.get("capabilities", [])
        if "analysis_turns_v1" not in capabilities:
            raise WslClientError("This Linux runtime cannot run an analysis in turns; update MetaPool")
        if window_copy not in {"kept", "deleted"}:
            raise ValueError("The window's copy is kept or deleted")
        self._cancel_requested.clear()
        if not self.catalog_cache["databases"]:
            self.catalog()
        database = self.catalog_cache["databases"].get(str(spec.database_root))
        if database is None:
            raise WslClientError("Select a database from this Linux runtime catalogue")

        def mapped(value):
            path = io_path(value).resolve(strict=True)
            if not path.is_file():
                raise WslClientError("Selected input is not a file")
            return self._map_path(path)

        samples = [(spec.input1, spec.input2)] + list(spec.extra_samples)
        arguments = {"samples": [{"input1": mapped(first), "input2": mapped(second) if second is not None else None}
                                 for first, second in samples],
                     "mode": spec.mode, "database_id": database["db_id"], "engine_build_id": spec.engine_build_id,
                     "memory_budget_mb": spec.memory_budget_mb, "output_drive": output_drive}
        if window_copy != "kept" and "analysis_turns_v2" in capabilities:
            arguments["window_copy"] = window_copy
        value = self._long_rpc("plan_turns", arguments)
        turns, unfit, rooms = value.get("turns"), value.get("unfit"), value.get("rooms")
        sizes = lambda item: isinstance(item, dict) and all(type(item.get(key)) is int for key in ("planned", "strict"))
        # every sample once: in one turn, or among those that do not fit
        if (not isinstance(turns, list) or not isinstance(unfit, list) or not all(isinstance(t, list) and t for t in turns)
                or sorted([i for turn in turns for i in turn] + unfit) != list(range(len(samples)))
                or not sizes(rooms) or not isinstance(value.get("needs"), list) or len(value["needs"]) != len(turns)
                or not isinstance(value.get("unfit_needs"), list) or len(value["unfit_needs"]) != len(unfit)
                or not all(sizes(item) for item in value["needs"] + value["unfit_needs"])
                or not isinstance(value.get("samples"), list) or len(value["samples"]) != len(samples)
                or "stays" in value and type(value["stays"]) is not int):
            raise WslClientError("Malformed plan of turns")
        if "stays" not in value:
            value["stays"] = value.get("copies")   # an older runtime keeps every copy
        return value

    def release_run(self, run_id):
        """An analysis in turns frees the Linux disk of a finished turn. Only after this window
        holds a verified copy of its results; the worker reads that copy again itself before it
        deletes anything (wsl_worker.release_run)."""
        self.connect()
        if "analysis_turns_v1" not in self._hello.get("capabilities", []):
            raise WslClientError("This Linux runtime cannot run an analysis in turns; update MetaPool")
        _identifier(run_id, "run id")
        with self._cache_guard:
            verified = run_id in self._views
        if not verified:
            raise WslClientError("The window has no verified copy of this analysis; its results stay in Linux")
        self._cancel_requested.clear()
        value = self._long_rpc("release_run", {"run_id": run_id})
        if (not isinstance(value, dict) or value.get("run_id") != run_id or value.get("released") is not True
                or type(value.get("freed_bytes")) is not int):
            raise WslClientError("Malformed release answer")
        self._cache_state(self._rpc("status", {"run_id": run_id})["state"])
        return value

    def find_created(self, request_key):
        """The job a create with this request key made (None: none was made), asked before the
        inputs are read again: a lost answer is recovered even if an original changed since."""
        self.connect()
        if "analysis_turns_v1" not in self._hello.get("capabilities", []):
            raise WslClientError("This Linux runtime cannot run an analysis in turns; update MetaPool")
        value = self._rpc("find_created", {"request_key": request_key})
        if not isinstance(value, dict) or "run_id" not in value:
            raise WslClientError("Malformed answer about a created job")
        if value["run_id"] is None:
            return None
        run_id = _identifier(value["run_id"], "run id")
        self._cache_state(value["state"])
        return run_id

    def linux_drive(self):
        """The Windows drive that holds the Linux disk, as the worker finds it now (None: unknown)."""
        self.connect()
        if "analysis_turns_v1" not in self._hello.get("capabilities", []):
            raise WslClientError("This Linux runtime cannot run an analysis in turns; update MetaPool")
        drive = self._rpc("linux_drive", {}).get("drive")
        if drive is not None and not (isinstance(drive, str) and re.fullmatch(DRIVE_NAME, drive)):
            raise WslClientError("Malformed drive of the Linux disk")
        return drive

    def cleanup_survey(self):
        """«Debug…»: what this runtime's analyses, the copies of their reads and the account's other
        runtimes hold on the Linux disk, and the disk itself (wsl_worker.cleanup_survey). Nothing is changed."""
        self.connect()
        if "cleanup_v1" not in self._hello.get("capabilities", []):
            raise WslClientError(CLEANUP_UNSUPPORTED)
        self._cancel_requested.clear()
        value = self._long_rpc("cleanup_survey", {})
        # every field the window shows is checked here, so a damaged answer is refused, not drawn
        if (not isinstance(value, dict) or not isinstance(value.get("items"), list)
                or not isinstance(value.get("runtimes"), list) or not isinstance(value.get("imports"), dict)
                or not _valid_disk(value.get("disk")) or not _count(value.get("more"))
                or not _count(value.get("trash_bytes"), True) or not _count(value["imports"].get("bytes"))
                or not _count(value["imports"].get("free_bytes"), True) or not _count(value["imports"].get("count"), True)
                or not _count(value.get("runtime_number"), True) or not _count(value.get("others_running"), True)
                or not _count(value.get("caches_bytes"), True)):
            raise WslClientError("Malformed survey of the Linux disk")
        for item in value["items"]:
            if not _valid_survey_item(item):
                raise WslClientError("Malformed job in the survey of the Linux disk")
            _identifier(item.get("id"), "job id")
        for runtime in value["runtimes"]:
            if not _valid_runtime(runtime):
                raise WslClientError("Malformed runtime in the survey of the Linux disk")
        ids = [item["id"] for item in value["items"]]
        numbers = [runtime["number"] for runtime in value["runtimes"]]
        if len(set(ids)) != len(ids) or len(set(numbers)) != len(numbers):
            raise WslClientError("Malformed survey of the Linux disk")      # each one row of the window
        return value

    def cleanup(self, *, runs=(), finished=(), runtimes=(), imports=False, trash=False):
        """«Debug…»: deletes what the user picked — unfinished jobs and leftovers (`runs`), the working
        files of completed jobs (`finished`: their results stay), the analyses of other runtimes, copies of
        reads no unfinished job needs, deletions cut short; the worker refuses what may not go (a running
        job, a completed one in `runs`, a runtime in use) item by item. Deleted jobs leave the job list."""
        self.connect()
        if "cleanup_v1" not in self._hello.get("capabilities", []):
            raise WslClientError(CLEANUP_UNSUPPORTED)
        self._cancel_requested.clear()
        runs = list(dict.fromkeys(_identifier(run_id, "run id") for run_id in runs))
        finished = list(dict.fromkeys(_identifier(run_id, "run id") for run_id in finished))
        if any(type(number) is not int or number < 0 for number in runtimes):
            raise WslClientError("Malformed runtime number")
        runtimes = list(dict.fromkeys(runtimes))
        jobs = [("runs", run_id) for run_id in runs] + [("finished", run_id) for run_id in finished]
        parts = [jobs[start:start + CLEANUP_PART] for start in range(0, len(jobs), CLEANUP_PART)] or [[]]
        total = {"freed_bytes": 0, "done": [], "failed": [], "stopped": False, "disk": None}
        for index, part in enumerate(parts):
            if index and self._cancel_requested.is_set():
                total["stopped"] = True         # Stop between two parts: the rest is kept
                break
            last = index == len(parts) - 1      # the other items go with the last part, after the jobs
            request = {"runs": [run_id for kind, run_id in part if kind == "runs"],
                       "finished": [run_id for kind, run_id in part if kind == "finished"],
                       "runtimes": runtimes if last else [], "imports": bool(imports) and last,
                       "trash": bool(trash) and last}
            value = self._long_rpc("cleanup", request)
            self._check_cleanup_answer(value, request)
            gone = {item["item"] for item in value["done"]} & set(request["runs"])
            with self._cache_guard:
                for run_id in gone:
                    self._records.pop(run_id, None)
                    self._local_failures.pop(run_id, None)
            total["freed_bytes"] += value["freed_bytes"]
            total["done"] += value["done"]
            total["failed"] += value["failed"]
            total["disk"] = value["disk"]
            if value["stopped"]:
                total["stopped"] = True
                break
        return total

    @staticmethod
    def _check_cleanup_answer(value, request):
        """The worker's answer to one deletion (wsl_worker.cleanup) — only what was asked for, each item
        once in what was done and once in what was not (an item partly deleted is in both), byte counts that
        add up, and the disk as the survey has it."""
        asked = (set(request["runs"]) | set(request["finished"]) | {f"runtime-v{number}" for number in request["runtimes"]}
                 | ({"imports"} if request["imports"] else set()) | ({"trash"} if request["trash"] else set()))
        if (not isinstance(value, dict) or not _count(value.get("freed_bytes"))
                or not isinstance(value.get("done"), list) or not isinstance(value.get("failed"), list)
                or not _valid_disk(value.get("disk")) or not isinstance(value.get("stopped"), bool)
                or any(not isinstance(item, dict) or item.get("item") not in asked or not _count(item.get("freed_bytes"))
                       for item in value["done"])
                or any(not isinstance(item, dict) or item.get("item") not in asked
                       or not isinstance(item.get("error"), str) or len(item["error"]) > 4096 for item in value["failed"])):
            raise WslClientError("Malformed cleanup answer")
        done, failed = [item["item"] for item in value["done"]], [item["item"] for item in value["failed"]]
        if (len(set(done)) != len(done) or len(set(failed)) != len(failed)
                or value["freed_bytes"] != sum(item["freed_bytes"] for item in value["done"])):
            raise WslClientError("Malformed cleanup answer")

    def create(self, spec, *, request_key=None, expected_inputs=None, output_drive=None):
        """`request_key` (an analysis in turns): the job a create with this key made is answered
        if there is one, before the inputs are read. `expected_inputs`: for each sample, the SHA-256
        of its R1 (and R2) when the turns were planned — a file that differs now is refused
        (InputsChanged) before anything is sent. `output_drive`: where the window saves the
        turn's results, for the job's room (greedy_jobs._LevelGroups._window_copy)."""
        self._cancel_requested.clear()
        if request_key is not None:
            existing = self.find_created(request_key)
            if existing is not None:
                return existing
        payload = self._spec(spec)
        if expected_inputs is not None:
            pins = [payload["input1"], payload["input2"]] + [pin for sample in payload.get("samples", [])
                                                              for pin in (sample["input1"], sample["input2"])]
            # a sample of single reads is one file: the count names one SHA-256 (turns.count_sample), the spec's R2 is None
            found = [[pin["sha256"] for pin in pins[i:i + 2] if pin is not None] for i in range(0, len(pins), 2)]
            changed = [index for index, (now, then) in enumerate(zip(found, expected_inputs))
                       if then is not None and [value for value in then if value is not None] != now]
            if len(found) != len(expected_inputs) or changed:
                raise InputsChanged(changed or list(range(len(found))))
        arguments = {"spec": payload}
        if request_key is not None:
            # one turn of an analysis in turns; asked again, the worker answers the job it made
            arguments["request_key"] = request_key
            if output_drive is not None:
                arguments["output_drive"] = output_drive
        value = self._long_rpc("create", arguments)
        self._check_input_receipts(payload, value.get("input_receipts"))
        run_id = _identifier(value.get("run_id"), "run id")
        self._cache_state(value["state"])
        return run_id

    def _cache_state(self, value):
        if not isinstance(value, dict):
            raise WslClientError("Malformed native job state")
        run_id = _identifier(value.get("run_id"), "run id")
        if value.get("state") not in {state.value for state in RunState}:
            raise WslClientError("Unknown native job state")
        record = copy.deepcopy(value)
        record["native_result_path"] = record.get("result_path")
        with self._cache_guard:
            view = self._views.get(run_id)
            record["result_path"] = view["classification"] if view else None
            record["result_available_locally"] = view is not None
            if view is None and value["state"] == "completed" and run_id in self._local_failures:
                # a released job cannot be fetched again: nothing to resume
                record.update(state="failed", native_state="completed", error=self._local_failures[run_id],
                              can_resume=not value.get("released"))
            if view:
                record.update({key: item for key, item in view.items()
                               if key in {"objects_tsv", "objects_csv", "taxa_tsv", "html_report", "report_path",
                                          "saved_folder"}})
            self._records[run_id] = record
        return record

    @property
    def cached_runs(self):
        """Newest first; built when read, not once per cached record (that was N²)."""
        with self._cache_guard:
            return [copy.deepcopy(self._records[key]) for key in sorted(self._records, reverse=True)]

    def refresh_runs(self):
        records, seen, cursors = [], set(), set()
        arguments = {"limit": 10}
        while True:
            value = self._rpc("list_runs", arguments)
            runs = value.get("runs")
            if not isinstance(runs, list) or len(runs) > 10 or "next_cursor" not in value:
                raise WslClientError("Malformed native history page")
            for record in runs:
                if not isinstance(record, dict):
                    raise WslClientError("Malformed native history record")
                run_id = _identifier(record.get("run_id"), "history run id")
                if run_id in seen:
                    raise WslClientError("Native history repeats a job across pages")
                seen.add(run_id)
                records.append(record)
            cursor = value["next_cursor"]
            if cursor is None:
                break
            _identifier(cursor, "history cursor")
            if not runs or cursor != runs[-1]["run_id"] or cursor in cursors:
                raise WslClientError("Native history cursor stalled or differs from its page")
            cursors.add(cursor)
            arguments = {"limit": 10, "cursor": cursor}
        for record in records:
            # a turn kept in its saved folder is looked at by size here, read whole when opened
            self._load_mirror(record["run_id"], released=bool(record.get("released")), full=False)
            self._cache_state(record)
        return self.list_runs()

    def list_runs(self):
        return self.cached_runs

    def load(self, run_id):
        with self._cache_guard:
            if run_id not in self._records:
                raise WslClientError("Job is not in the cached history; refresh it in the background")
            return copy.deepcopy(self._records[run_id])

    def _progress_message(self, message):
        if message.get("scope") == "database":
            task_id = message.get("task_id")
            if task_id != self._active_task:
                return
            completed, total = message.get("completed_parts"), message.get("total_parts")
            if (type(completed) is not int or type(total) is not int or not 0 <= completed <= total
                    or self.cached_build is None or total != self.cached_build["total_parts"]):
                return
            text = _string(message.get("message"), "database progress message")
            self._build_record(completed_parts=completed, message=text)
            if self.on_package_progress is not None:
                self.on_package_progress({"scope": "database", "task_id": task_id, "completed_parts": completed,
                                          "total_parts": total, "message": text})
            return
        run_id = message.get("run_id")
        if run_id != self._active_run:
            return
        try:
            state = RunState(message["state"])
            completed, total = message["completed_parts"], message["total_parts"]
            if type(completed) is not int or type(total) is not int or not 0 <= completed <= total:
                raise WslClientError("Invalid native progress count")
            if state == RunState.COMPLETED:
                state = RunState.FINALIZING
                text = 'Linux finished the analysis; verifying the transfer of the full report…'
            else:
                text = _string(message.get("message"), "progress message")
            if self.on_progress is not None:
                self.on_progress(ProgressEvent(state, completed, total, text))
        except (KeyError, ValueError):
            return

    def _check_cancelled(self, kind=None):
        if self._cancel_requested.is_set():
            raise ProcessCancelled({"build_database": "Database build stopped",
                                    "preflight": "Input preparation stopped; nothing was started",
                                    "create": "Input preparation stopped; nothing was started"}.get(
                                        kind or self._active_kind, "Result transfer stopped; native checkpoints are kept"))

    def cancel(self):
        # Called directly by a GUI callback: never wait for remote completion.
        self._cancel_requested.set()
        target = ({"task_id": self._active_task} if self._active_task is not None
                  else {"run_id": self._active_run} if self._active_run is not None else None)
        if self._transport is not None and target is not None:
            try:
                self._cancel_handle = self._transport.request("cancel", target, wait=False)
            except WslClientError:
                # The executing background request reports disconnection. A
                # Tk callback must not block or raise while requesting stop.
                pass

    def _view(self, run_id, root, details):
        results = root / "results"
        report = results / "report"
        return {"run_id": run_id, "classification": str(results / "classification.tsv"),
                "result_path": str(results / "classification.tsv"), "objects_tsv": str(report / "objects.tsv"),
                "objects_csv": str(report / "objects.csv"), "taxa_tsv": str(report / "taxa.tsv"),
                "html_report": str(report / "report.html"), "report_path": str(report),
                "results_sqlite": str(report / "results.sqlite"), "results_root": str(results),
                "krona_html": str(krona_chart(results)) if krona_chart(results) is not None else None,
                "batch_samples": str(results / "batch" / "samples.json") if (results / "batch" / "samples.json").is_file() else None,
                "summary": details["summary"],
                "report_summary": details["report"], "native_state": details["native_state"],
                "receipt_sha256": details.get("receipt_sha256")}

    def _moved_view(self, run_id, details):
        """The view of a turn kept only in its saved folder: the same files, in that folder's
        layout (results/folder.py) — report/, kaiju/, batch/ and samples/ where they are, the rest
        under raw/."""
        folder = io_path(details["folder"])
        report = folder / "report"
        chart = krona_chart(folder)
        return {"run_id": run_id, "classification": str(folder / "raw" / "classification.tsv"),
                "result_path": str(folder / "raw" / "classification.tsv"), "objects_tsv": str(report / "objects.tsv"),
                "objects_csv": str(report / "objects.csv"), "taxa_tsv": str(report / "taxa.tsv"),
                "html_report": str(report / "report.html"), "report_path": str(report),
                "results_sqlite": str(report / "results.sqlite"), "results_root": str(folder),
                "krona_html": str(chart) if chart is not None else None,
                "batch_samples": (str(folder / "batch" / "samples.json")
                                  if details.get("batch_index") and (folder / "batch" / "samples.json").is_file() else None),
                "summary": details["summary"], "report_summary": details["report"],
                "native_state": details["native_state"], "receipt_sha256": details["receipt_sha256"],
                "saved_folder": details["folder"]}

    def _moved(self, run_id) -> bool:
        """This job's results are kept only in their saved folder — its record is here and the
        window's copy is gone (while that copy is here the move has not finished, and it is used)."""
        return (self.cache_root / MOVED / run_id / "moved.json").is_file() and not (self.cache_root / run_id).exists()

    def _load_moved(self, run_id, *, full=True, check=None):
        """A turn kept only in its saved folder, checked there: `full`, every byte (Stop:
        `check`), else sizes. What a move stopped half-way left (the window's copy renamed aside) is
        deleted only after a check of every byte, with the folder's files held."""
        record = self.cache_root / MOVED / run_id
        folder = "?"
        leftovers = full and bool(_moved_leftovers(self.cache_root, run_id))
        try:
            try:
                folder = json.loads((record / "moved.json").read_text(encoding="utf-8")).get("folder", "?")
            except (OSError, ValueError, AttributeError):
                pass
            with HeldFiles() as hold:
                details = verify_moved_copy(record, run_id=run_id, runtime_id=self.config["runtime_id"],
                                            linux_root=self.config["linux_root"],
                                            runtime_fingerprint=self.config["runtime_fingerprint"],
                                            worker_manifest_sha256=self.config["worker_manifest_sha256"], full=full,
                                            check=check, hold=hold if leftovers else None)
                if leftovers:
                    if check is not None:
                        check()     # a Stop as the last file was read
                    hold.recheck()
                    _clean_moved_leftovers(self.cache_root, run_id)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, WslClientError) as error:
            with self._cache_guard:
                self._views.pop(run_id, None)
                self._local_failures[run_id] = MOVED_COPY_MESSAGE.format(folder=folder, reason=str(error))
            return None
        view = self._moved_view(run_id, details)
        with self._cache_guard:
            self._views[run_id] = view
            self._invalid_mirrors.discard(run_id)
            self._local_failures.pop(run_id, None)
        return view

    def move_results(self, run_id, folder, *, check=None):
        """An analysis in turns that keeps each turn only in the chosen folder deletes the
        window's copy of a turn once the folder it was saved to is read again and found equal to
        the job's certificate, every file (move_window_copy). Returns {"folder", "freed_bytes",
        "classification"}: the turn opens from that folder from then on."""
        _identifier(run_id, "run id")
        with self._cache_guard:
            view = copy.deepcopy(self._views.get(run_id))
        if view is None:
            raise WslClientError("The window has no verified copy of this analysis; nothing was deleted")
        answer = move_window_copy(self.cache_root, run_id, folder, receipt_sha256=view.get("receipt_sha256") or "",
                                  runtime_id=self.config["runtime_id"], linux_root=self.config["linux_root"],
                                  runtime_fingerprint=self.config["runtime_fingerprint"],
                                  worker_manifest_sha256=self.config["worker_manifest_sha256"], check=check)
        moved = self._load_moved(run_id, full=False)   # read whole by the move just now
        if moved is None:
            with self._cache_guard:
                raise WslClientError(self._local_failures.get(run_id) or "The moved result could not be opened")
        with self._cache_guard:
            record = self._records.get(run_id)
            if record is not None:
                record.update(result_path=moved["classification"], result_available_locally=True,
                              saved_folder=moved["saved_folder"],
                              **{key: moved[key] for key in ("objects_tsv", "objects_csv", "taxa_tsv",
                                                             "html_report", "report_path")})
        return dict(answer, classification=moved["classification"])

    def _load_mirror(self, run_id, *, released=False, full=True, check=None):
        """A broken local copy must not hide unrelated native history. A job kept only in its
        saved folder is read there (`full`: byte for byte, Stop: `check`; the job list looks at sizes
        only)."""
        if self._moved(run_id):
            return self._load_moved(run_id, full=full, check=check)
        try:
            view = self._read_mirror(run_id)
            if view is None:
                with self._cache_guard:
                    self._views.pop(run_id, None)
                    if released:   # its Linux copy is gone too
                        self._local_failures[run_id] = RELEASED_COPY_MESSAGE.format(folder=self.cache_root / run_id)
            return view
        except (OSError, ValueError, KeyError, TypeError, RecursionError, WslClientError) as error:
            with self._cache_guard:
                self._views.pop(run_id, None)
                self._invalid_mirrors.add(run_id)
                self._local_failures[run_id] = (
                    RELEASED_COPY_MESSAGE.format(folder=self.cache_root / run_id) + " " + str(error) if released else
                    "The local copy of the result is missing or damaged. Press “Resume” to fetch a verified copy "
                    "from Linux. Earlier local files are kept. " + str(error))
            return None

    def _read_mirror(self, run_id):
        _identifier(run_id, "run id")
        path = self.cache_root / "receipts" / (run_id + ".json")
        root = self.cache_root / run_id
        self._reject_redirects(path)
        self._reject_redirects(root)
        if path.is_file():
            mirror = json.loads(path.read_text(encoding="utf-8"))
        elif root.is_dir() and (root / "export-receipt.json").is_file():
            # Recover a crash after atomic bundle publication but before its
            # small Windows view receipt was written. Native provenance stays
            # untouched and all bytes/context are verified again below.
            receipt = json.loads((root / "export-receipt.json").read_text(encoding="utf-8"))
            receipt["receipt_sha256"] = sha256_file(root / "export-receipt.json")
            mirror = {"schema_version": 1, "runtime_fingerprint": self.config["runtime_fingerprint"], "receipt": receipt}
        else:
            if root.exists() or path.exists():
                raise WslClientError("Cached result lacks a complete delivery receipt")
            return None
        if not isinstance(mirror, dict):
            raise WslClientError("Cached receipt must be a JSON object")
        if mirror.get("runtime_fingerprint") != self.config["runtime_fingerprint"]:
            raise WslClientError("Cached result belongs to another pinned runtime")
        details = verify_result_bundle(root, mirror["receipt"], run_id=run_id,
                                       runtime_id=self.config["runtime_id"], linux_root=self.config["linux_root"],
                                       runtime_fingerprint=self.config["runtime_fingerprint"],
                                       worker_manifest_sha256=self.config["worker_manifest_sha256"])
        if not path.is_file():
            atomic_json(path, mirror)
        view = self._view(run_id, root, details)
        with self._cache_guard:
            self._views[run_id] = view
            self._invalid_mirrors.discard(run_id)
            self._local_failures.pop(run_id, None)
        return view

    def _isolate_invalid_mirror(self, run_id):
        """Preserve rejected local bytes before an explicitly requested retry."""
        _identifier(run_id, "run id")
        self._reject_redirects(self.cache_root)
        entries = ((self.cache_root / run_id, "bundle"),
                   (self.cache_root / "receipts" / (run_id + ".json"), "receipt.json"))
        # Validate both paths before moving either one. Never follow a cache
        # junction or symbolic link into another directory during recovery.
        for path, _ in entries:
            self._reject_redirects(path)
        existing = [(path, name) for path, name in entries if path.exists()]
        if existing:
            quarantine = staging_directory(self.cache_root, ".quarantine-" + run_id + "-")
            for source, name in existing:
                self._reject_redirects(source)
                self._reject_redirects(quarantine)
                destination = quarantine / name
                if destination.exists() or destination.is_symlink():
                    raise FileExistsError("Recovery destination already exists")
                source.rename(destination)
        with self._cache_guard:
            self._invalid_mirrors.discard(run_id)

    def result_view(self, result):
        value = io_path(result)
        with self._cache_guard:
            for view in self._views.values():
                if io_path(view["classification"]) == value:
                    return copy.deepcopy(view)
        raise WslClientError("Result has no locally verified cached view")

    def execute(self, run_id, *, cancel_event=None):
        _identifier(run_id, "run id")
        if cancel_event is not None and not isinstance(cancel_event, threading.Event):
            raise TypeError("Owned analysis cancellation must be a threading.Event")
        if not self._execute_guard.acquire(blocking=False):
            raise WslClientError("This WSL client already owns an executing job")
        self._active_run = run_id
        self._cancel_requested.clear()
        relay_finished, relay = threading.Event(), None
        def check_start_cancelled():
            if cancel_event is not None and cancel_event.is_set():
                self._cancel_requested.set()
            self._check_cancelled()
        try:
            # The GUI owns its token before this method begins. Never erase a
            # stop that arrived while create/restore finished or connect ran.
            check_start_cancelled()
            self.connect()
            check_start_cancelled()
            handle = self._transport.request("execute", {"run_id": run_id}, wait=False)
            if self._cancel_requested.is_set() or cancel_event is not None and cancel_event.is_set():
                # A prior cancel may have reached the worker before its execute
                # request. Repeat only after enqueueing our explicit run ID.
                self.cancel()
            if cancel_event is not None:
                def relay_owner_stop():
                    while not relay_finished.wait(.02):
                        if cancel_event.is_set():
                            self.cancel()
                            return
                relay = threading.Thread(target=relay_owner_stop, name="wsl-owner-cancel-monitor", daemon=True)
                relay.start()
            value = handle.wait()
            if value.get("run_id") != run_id or value.get("state", {}).get("state") != "completed":
                raise WslClientError("Worker execute did not confirm the completed job")
            check_start_cancelled()
            released = bool(value["state"].get("released"))
            moved = self._moved(run_id)
            view = self._load_mirror(run_id, released=released, check=check_start_cancelled)
            if view is None and (released or moved):
                # nothing to fetch, and the damaged copy is the only one: it is left where it is;
                # a turn kept only in its saved folder is not exported again either
                with self._cache_guard:
                    failure = self._local_failures.get(run_id)
                raise WslClientError(failure if moved and failure else
                                     RELEASED_COPY_MESSAGE.format(folder=self.cache_root / run_id))
            if view is None:
                if run_id in self._invalid_mirrors:
                    self._isolate_invalid_mirror(run_id)
                self.cache_root.mkdir(parents=True, exist_ok=True)
                with claimed(self.claims, self.cache_root / ("." + run_id + ".transfer-" + uuid.uuid4().hex)) as staging:
                    view = self._fetch(run_id, staging, check_start_cancelled)
                with self._cache_guard:
                    self._views[run_id] = view
            with self._cache_guard:
                self._local_failures.pop(run_id, None)
            self._cache_state(value["state"])
            return Path(view["classification"])
        except Exception as error:
            try:
                state = self._rpc("status", {"run_id": run_id})["state"]
                if state.get("state") == "completed":
                    with self._cache_guard:
                        self._local_failures[run_id] = ("Result transfer/verification: " if self.on_this_linux else
                                                        "Windows result transfer/verification: ") + str(error)
                self._cache_state(state)
            except Exception:
                with self._cache_guard:
                    state = copy.deepcopy(self._records.get(run_id, {"run_id": run_id, "completed_parts": 0, "total_parts": 0}))
                state.update(state="failed", error=str(error), result_path=None, can_resume=False)
                self._cache_state(state)
            raise
        finally:
            relay_finished.set()
            if relay is not None:
                relay.join(timeout=.1)
            self._active_run = None
            self._execute_guard.release()

    def _fetch(self, run_id, staging, check) -> dict:
        """The results copied from Linux into `staging`, verified, and given their name; their view."""
        staging.mkdir()
        try:
            arguments = {"run_id": run_id, "destination": self._map_path(staging)}
            if "compact_export_v1" in self._hello.get("capabilities", []):
                arguments["compact"] = True
            receipt = self._long_rpc("export_results", arguments)
            check()
            details = verify_result_bundle(staging, receipt, run_id=run_id,
                                           runtime_id=self.config["runtime_id"], linux_root=self.config["linux_root"],
                                           runtime_fingerprint=self.config["runtime_fingerprint"],
                                           worker_manifest_sha256=self.config["worker_manifest_sha256"])
            destination = self.cache_root / run_id
            publish_directory(staging, destination, check_cancelled=check)
        except BaseException:
            # An unpublished transfer copy is never reused; it must not
            # pile up (multi-GB each) under work/wsl-client.
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            raise
        atomic_json(self.cache_root / "receipts" / (run_id + ".json"),
                    {"schema_version": 1, "runtime_fingerprint": self.config["runtime_fingerprint"], "receipt": receipt})
        return self._view(run_id, destination, details)

    def clear_unfinished(self) -> int:
        """The copies of results that windows killed meanwhile left half-made, here and in the folders results are
        saved to, are deleted; the number of them (platform/unfinished.py)."""
        caches = self.cache_root.parent
        return sweep(self.claims, [cache for cache in caches.iterdir() if cache.is_dir()] if caches.is_dir() else [])

    def _write_stderr_log(self):
        tail = decode_wsl_output(bytes(self._transport.stderr_tail)) if self._transport is not None else ""
        if tail:
            self.cache_root.mkdir(parents=True, exist_ok=True)
            (self.cache_root / "worker-stderr.log").write_text(tail, encoding="utf-8")
        startup = bytes(getattr(self._transport, "stdout_tail", b""))
        if startup:
            self.cache_root.mkdir(parents=True, exist_ok=True)
            (self.cache_root / "worker-startup-stdout.bin").write_bytes(startup)

    def close(self, timeout=20):
        self._cancel_requested.set()
        if self._transport is None:
            self._clear_export_session()
            return {"worker_exit_confirmed": True, "worker_started": False}
        try:
            return self._transport.close(timeout=timeout)
        finally:
            try:
                self._write_stderr_log()
            finally:
                self._clear_export_session()
