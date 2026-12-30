"""A package is selected explicitly and pinned for the entire job.

An engine.json claim alone never certifies biological equivalence. Inspection
checks actual binary hashes and CLI text; differential tests are separate.
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time
from types import MappingProxyType
from typing import Mapping


class EngineError(ValueError):
    pass


# (path, device, inode, size, mtime_ns, ctime_ns) -> SHA-256 of a file already read
# in this process. Pins are re-checked many times per job (every Greedy chunk
# verifies engine, database parts and sources); an unchanged file is not read
# again. File times are coarse (one clock tick), so a same-size rewrite within
# a tick keeps the identity: like git's "racily clean" rule, a digest is cached
# only for a file last changed STABLE_NS before it was read and unchanged while
# it was read. Any later write then moves mtime/ctime past the cached values.
_HASHED: dict[tuple, str] = {}
STABLE_NS = 2_000_000_000
# Digests of large files also survive the process (use_hash_store): a database of
# hundreds of GB would otherwise be read in full in every new window session.
# Stored by (inode, size, mtime_ns, ctime_ns): the device number changes between
# WSL boots, and a move on one disk keeps all four. From 16 MiB: the per-part
# arrays of a packed database (~55 MB each on nr_euk, ~10 GB in all) are
# otherwise read again in every session. Other processes append too (a
# database builder while a window is open): a miss reads the lines added since.
_SAVED: dict[tuple, str] = {}
_store: Path | None = None
_store_read = 0  # bytes of the store already in _SAVED
_store_lock = threading.Lock()
STORE_MIN_BYTES = 16 * 1024 * 1024
HASH_WORKERS = 8


def _identity_key(path: Path) -> tuple:
    # the path is made absolute, not resolved link by link: that took most of a look, and what a link leads
    # to is told by the device and the inode, which are the file's own.
    status = os.stat(path)
    return (os.path.abspath(path), status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns,
            status.st_ctime_ns)


def default_hash_store() -> Path:
    """The Linux user's store, shared by the worker and the database builders."""
    return Path.home() / ".local/share/metapool/file-hashes.txt"


def use_hash_store(path: str | Path) -> None:
    """Keep digests of large settled files in this append-only text file."""
    global _store, _store_read
    path = Path(path)
    with _store_lock:
        _SAVED.clear()
        _store, _store_read = path, 0
        _read_store()
    path.parent.mkdir(parents=True, exist_ok=True)


def _read_store() -> None:
    """The lines appended since the last read (with _store_lock held). A line
    still being written is read next time; a store cut short is read again."""
    global _store_read
    if _store is None:
        return
    try:
        with _store.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            if size < _store_read:
                _SAVED.clear()
                _store_read = 0
            stream.seek(_store_read)
            data = stream.read(size - _store_read)
    except FileNotFoundError:
        return
    complete = data[:data.rfind(b"\n") + 1]
    for line in complete.decode("ascii", errors="replace").splitlines():
        fields = line.split()
        if len(fields) == 5 and len(fields[4]) == 64 and all(field.isdigit() for field in fields[:4]):
            _SAVED[tuple(int(field) for field in fields[:4])] = fields[4]
    _store_read += len(complete)


def _remember(key: tuple, digest: str) -> None:
    if _store is None or key[3] < STORE_MIN_BYTES:
        return
    with _store_lock:
        if key[2:] not in _SAVED:
            _SAVED[key[2:]] = digest
            try:
                with _store.open("a", encoding="ascii") as stream:
                    stream.write(" ".join(map(str, key[2:])) + " " + digest + "\n")
            except OSError:
                pass  # only a later session reads the file again


def cached_sha256(path: str | Path, compute) -> str:
    """compute(path) once per unchanged, settled file identity."""
    path = Path(path)
    key = _identity_key(path)
    digest = _HASHED.get(key) or _SAVED.get(key[2:])
    if digest is None and _store is not None and key[3] >= STORE_MIN_BYTES:
        with _store_lock:
            _read_store()
        digest = _SAVED.get(key[2:])
    if digest is None:
        digest = compute(path)
        if _identity_key(path) == key and time.time_ns() - max(key[4], key[5]) > STABLE_NS:
            if len(_HASHED) > 65536:
                _HASHED.clear()
            _HASHED[key] = digest
            _remember(key, digest)
    return digest


def parallel_files(function, paths) -> list:
    """function(path) for many files at once (hashing releases the GIL)."""
    paths = list(paths)
    if len(paths) < 2:
        return [function(path) for path in paths]
    with ThreadPoolExecutor(min(HASH_WORKERS, len(paths))) as pool:
        return list(pool.map(function, paths))


DROP_CACHE_BYTES = 64 * 1024 * 1024


def _drop_pages(stream, start: int, end: int) -> bool:
    """Advice only: False (stop asking) when the file system refuses it."""
    try:
        os.posix_fadvise(stream.fileno(), start, end - start, os.POSIX_FADV_DONTNEED)
        return True
    except OSError:
        return False


def _read_sha256(path: str | Path, check=None, *, drop_cache: bool = False) -> str:
    # drop_cache (database parts and packs, at their pins): the read pages are
    # dropped every DROP_CACHE_BYTES. Hashing a database of hundreds of GB
    # would otherwise fill the page cache, which WSL shows as Windows memory
    # (Vmmem). Files read again right after their hash (observations, results)
    # keep their pages. Contents and the digest are unaffected.
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        drop = drop_cache and hasattr(os, "posix_fadvise")
        done = dropped = 0
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            if check is not None:
                check()
            digest.update(chunk)
            done += len(chunk)
            if drop and done - dropped >= DROP_CACHE_BYTES:
                drop, dropped = _drop_pages(stream, dropped, done), done
        if drop and done > dropped:
            _drop_pages(stream, dropped, done)
    return digest.hexdigest()


def sha256_file(path: str | Path, *, drop_cache: bool = False, check=None) -> str:
    # check() is called between blocks: Stop works during a long first hash.
    return cached_sha256(path, lambda path: _read_sha256(path, check, drop_cache=drop_cache))


def known_sha256(path: str | Path) -> str | None:
    """The digest of a file read before (in this process, or by one that kept it in the store) and unchanged since:
    one look at its size, times and inode. None: only reading it can tell."""
    key = _identity_key(Path(path))
    return _HASHED.get(key) or _SAVED.get(key[2:])


def known_digests(paths) -> tuple[tuple, int]:
    """What this process knows of these files, for another one to start with (`know`): (identity, digest) pairs of
    those read before and unchanged since, and the bytes of the others, which the other one would have to read."""
    pairs, unread = [], 0
    for path in paths:
        key = _identity_key(Path(path))
        digest = _HASHED.get(key) or _SAVED.get(key[2:])
        if digest is not None:
            pairs.append((key, digest))
        else:
            unread += key[3]
    return tuple(pairs), unread


def know(pairs) -> None:
    """Digests another process of this program has read (`known_digests`): each serves only while its file is the
    same, as those read here do."""
    _HASHED.update(pairs)


def hash_files(paths, *, drop_cache: bool = False, check=None) -> list[str]:
    """sha256_file of many files, in their order: a file whose digest is known is only looked at, here and now, and
    the others are read several at once. Every check of a database's files, with nothing to read in it, started a
    pool of threads (18 ms for 25 files, 29 for 56), and each chunk of Greedy makes four."""
    paths = [Path(path) for path in paths]
    digests = [known_sha256(path) for path in paths]
    unread = [number for number, digest in enumerate(digests) if digest is None]
    for number, digest in zip(unread, parallel_files(
            lambda number: sha256_file(paths[number], drop_cache=drop_cache, check=check), unread)):
        digests[number] = digest
    return digests


def contained_path(root: Path, relative: str) -> Path:
    relative_path = Path(relative)
    if relative_path.is_absolute():
        raise EngineError("Engine artifact paths must be relative")
    path = (root / relative_path).resolve()
    if not path.is_relative_to(root):
        raise EngineError("Engine artifact escapes versioned package")
    return path


@dataclass(frozen=True)
class EnginePin:
    root: Path
    build_id: str
    version: str
    upstream_commit: str
    build_kind: str
    patchset: str | None
    platform: str
    index_format: str
    executables: Mapping[str, Path]
    hashes: Mapping[str, str]
    artifacts: Mapping[str, Path]
    manifest_hash: str

    def files(self) -> list[Path]:
        """What `verify` reads."""
        return [self.root / "engine.json", *self.artifacts.values()]

    def verify(self) -> None:
        if sha256_file(self.root / "engine.json") != self.manifest_hash:
            raise EngineError("Pinned engine manifest changed during job")
        for key, artifact in self.artifacts.items():
            if not artifact.is_file() or sha256_file(artifact) != self.hashes[key]:
                raise EngineError(f"Pinned engine artifact changed: {key}")

    def executable(self, name: str) -> Path:
        self.verify()
        try:
            return self.executables[name]
        except KeyError as error:
            raise EngineError(f"Engine does not provide {name}") from error

    def require(self, *, index_format: str, required_patchset: str | None = None) -> None:
        if index_format != self.index_format:
            raise EngineError("Database index format differs from pinned engine")
        if required_patchset is not None and self.patchset != required_patchset:
            raise EngineError("Required Kaiju patchset cannot be replaced by ordinary upstream")


class EngineRegistry:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()

    def list_builds(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(path.parent.name for path in self.root.glob("*/engine.json"))

    def pin(self, build_id: str) -> EnginePin:
        # Choosing another build only affects a later pin/new job. There is no
        # active package overwrite or automatic update operation in this API.
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", build_id):
            raise EngineError("Invalid build ID")
        package = contained_path(self.root, build_id)
        manifest_path = package / "engine.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise EngineError(f"Cannot read engine manifest: {error}") from error
        for key in ("schema_version", "engine_name", "build_id", "upstream_version",
                    "upstream_commit", "build_kind", "platform", "adapter_protocol",
                    "index_format", "executables"):
            if key not in manifest:
                raise EngineError(f"Missing manifest field {key}")
        if manifest["schema_version"] != 1 or manifest["engine_name"] != "kaiju":
            raise EngineError("Unsupported engine manifest schema/name")
        if manifest["build_id"] != build_id or manifest["adapter_protocol"] != "kaiju-dna-v1":
            raise EngineError("Engine build ID or adapter protocol mismatch")
        if not re.fullmatch(r"[0-9a-f]{40}", manifest["upstream_commit"]):
            raise EngineError("A fixed full upstream commit is required")
        if manifest["build_kind"] not in {"upstream", "patched"}:
            raise EngineError("Invalid build kind")
        patchset = manifest.get("patchset")
        if manifest["build_kind"] == "patched" and not patchset:
            raise EngineError("Patched engine must identify its required patchset")
        if manifest["build_kind"] == "upstream" and patchset:
            raise EngineError("Upstream build cannot claim a patchset")
        if manifest["platform"] not in {"windows-native", "windows-cygwin", "linux"}:
            raise EngineError("Unsupported engine platform")
        artifacts, executables, hashes = {}, {}, {}
        specs = dict(manifest["executables"])
        specs.update({"runtime:" + k: v for k, v in manifest.get("runtime_files", {}).items()})
        for name, spec in specs.items():
            if not isinstance(spec, dict) or set(spec) != {"path", "sha256"}:
                raise EngineError(f"Artifact {name} must specify path and SHA-256")
            if not re.fullmatch(r"[0-9a-f]{64}", spec["sha256"]):
                raise EngineError(f"Invalid SHA-256 for {name}")
            artifacts[name] = contained_path(package, spec["path"])
            hashes[name] = spec["sha256"]
            if not name.startswith("runtime:"):
                executables[name] = artifacts[name]
        if "kaiju" not in executables:
            raise EngineError("Package lacks Kaiju executable")
        if manifest["platform"] == "windows-cygwin" and not manifest.get("runtime_files"):
            raise EngineError("Cygwin package must pin its runtime DLLs")
        result = EnginePin(package, build_id, manifest["upstream_version"],
                           manifest["upstream_commit"], manifest["build_kind"], patchset,
                           manifest["platform"], manifest["index_format"],
                           MappingProxyType(executables), MappingProxyType(hashes),
                           MappingProxyType(artifacts), sha256_file(manifest_path))
        result.verify()
        return result
