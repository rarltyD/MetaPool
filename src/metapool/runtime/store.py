"""Small atomic JSON records; large read tables stay on disk."""

from contextlib import contextmanager
from datetime import datetime, timezone
import ctypes
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
import uuid

from metapool.core.files import replace_with_retry
from metapool.engines.kaiju.registry import contained_path, sha256_file

_JOURNAL_LOCK = threading.Lock()
JOURNAL_SYNC_SECONDS = 1.0  # the journal of a run is written through to the disk at most this often
_journal_synced: tuple | None = None  # (the journal, when) of the last such write; under _JOURNAL_LOCK


class JobError(RuntimeError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def fsync_paths(paths) -> None:
    """Write files and their folders through to the disk before a checkpoint that
    pins them is committed: after a VM stop or a power loss a checkpoint must not
    name files that are still empty. Linux worker only; the
    legacy Windows backend cannot flush read-only handles."""
    if os.name == "nt":
        return
    folders = set()
    for path in paths:
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        folders.add(Path(path).parent)
    for folder in folders:
        descriptor = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        # OneDrive/scanners can briefly hold an otherwise writable Windows
        # state file. Retry only those Windows lock/access error codes; keep
        # the complete fsynced temporary and old JSON intact between attempts.
        replace_with_retry(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x100000, False, pid)
        if not handle:
            # Access denied is a live process, not permission to take its job.
            return ctypes.get_last_error() == 5
        try:
            return kernel.WaitForSingleObject(handle, 0) == 0x102
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


@contextmanager
def exclusive_file(path: Path, wait: float = 0.0):
    """A kernel-owned lock is released even if a worker is killed mid-write. `wait`: seconds to try for (a
    list of the jobs takes this lock for an instant to see whether a job runs, and a start at that instant failed)."""
    until = time.monotonic() + wait
    stream = path.open("a+b")
    locked = False
    try:
        if path.stat().st_size == 0:
            stream.write(b"\0")
            stream.flush()
        while not locked:
            stream.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError as error:
                if time.monotonic() >= until:
                    raise JobError("Analysis is already owned by a running worker") from error
                time.sleep(0.05)
        yield
    finally:
        try:
            if locked:
                stream.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        finally:
            stream.close()  # lets the lock go too


def file_lock_busy(path: Path) -> bool:
    if not path.exists():
        return False
    try:
        with exclusive_file(path):
            return False
    except JobError:
        return True


IMPORTS_LOCK = "imports.lock"


@contextmanager
def imports_lock(root: str | Path, *, exclusive: bool):
    """The copies of reads of a runtime (`imports/`), across processes. A create or a preflight
    holds it shared from taking a copy until its job is published (wsl_worker); whatever deletes copies — the
    worker's sweep, a release, «Debug…» — holds it exclusively, so it never deletes a copy that a job
    being made in another window or on the command line is about to name. A deletion never waits: it gets
    False and keeps the copies for later; a create waits while a deletion runs. Yields whether it is held."""
    path = Path(root) / IMPORTS_LOCK
    with path.open("a+b") as stream:
        if os.name == "nt":             # the unit tests on Windows: one holder at a time, a create waits
            import msvcrt
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK if exclusive else msvcrt.LK_LOCK, 1)
            except OSError:
                if not exclusive:
                    raise JobError("The copies of reads of this runtime stay locked") from None
                yield False
                return
            try:
                yield True
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            return
        import fcntl
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB if exclusive else fcntl.LOCK_SH)
        except BlockingIOError:
            yield False
            return
        yield True                      # closing the file lets go


def _owner_alive(lock: Path) -> bool:
    """The record in `active.lock` names a process that is running (an older version's worker: this one
    owns a job by an exclusive lock on a file of the kernel's, and writes the record for a reader only)."""
    if not (lock / "owner.json").is_file():
        return False
    try:
        owner = json.loads((lock / "owner.json").read_text(encoding="utf-8"))
        return process_alive(int(owner["pid"]))
    except (OSError, ValueError, KeyError, TypeError):
        return False


class RunStore:
    def __init__(self, project_root: str | Path):
        self.project_root = Path(project_root).resolve()
        self.runs_root = self.project_root / "runs"
        self.work_root = self.project_root / "work"

    def paths(self, run_id: str) -> tuple[Path, Path]:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", run_id):
            raise JobError("Invalid analysis ID")
        # An analysis's own folders are folders. A link in their place would have what is deleted, locked or
        # counted here (release, «Debug…») reach whatever it points at. Asked of the names themselves: what
        # contained_path gives is where a link leads, and never a link.
        if any((root / run_id).is_symlink() for root in (self.runs_root, self.work_root)):
            raise JobError(f"The folder of the analysis {run_id} is a link, not a folder of its own")
        return contained_path(self.runs_root, run_id), contained_path(self.work_root, run_id)

    def create(self, manifest: dict) -> str:
        run_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:12]
        run, work = self.paths(run_id)
        run.mkdir(parents=True, exist_ok=False)
        work.mkdir(parents=True, exist_ok=False)
        manifest = dict(manifest, run_id=run_id, created_at=utc_now())
        atomic_json(run / "manifest.json", manifest)
        atomic_json(run / "manifest.sha256.json",
                    {"sha256": sha256_file(run / "manifest.json")})
        self.update(run_id, state="prepared", completed_parts=0,
                    total_parts=len(manifest["database"]["parts"]),
                    result_path=None, error=None)
        return run_id

    def manifest(self, run_id: str) -> dict:
        run, _ = self.paths(run_id)
        try:
            saved = json.loads((run / "manifest.sha256.json").read_text(encoding="utf-8"))
            if sha256_file(run / "manifest.json") != saved["sha256"]:
                raise JobError("Immutable analysis configuration changed")
            result = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, KeyError) as error:
            raise JobError(f"Cannot read analysis configuration: {error}") from error
        if result.get("schema_version") != 1 or result.get("run_id") != run_id:
            raise JobError("Unsupported or mismatched analysis configuration")
        return result

    def update(self, run_id: str, **changes) -> dict:
        run, _ = self.paths(run_id)
        path = run / "state.json"
        previous = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        previous.update(changes)
        previous.update(run_id=run_id, updated_at=utc_now())
        atomic_json(path, previous)
        return previous

    def load(self, run_id: str) -> dict:
        run, work = self.paths(run_id)
        manifest = self.manifest(run_id)
        state = json.loads((run / "state.json").read_text(encoding="utf-8"))
        resumable = state["state"] != "completed"
        kernel_lock = work / "worker.lock"
        lock = work / "active.lock"
        if kernel_lock.exists():
            resumable = resumable and not file_lock_busy(kernel_lock)
        elif lock.exists():
            try:
                owner = json.loads((lock / "owner.json").read_text(encoding="utf-8"))
                resumable = resumable and not process_alive(int(owner["pid"]))
            except (OSError, ValueError, KeyError):
                # A crash before the diagnostic owner record was committed
                # cannot leave a live kernel file lock behind.
                resumable = resumable and not file_lock_busy(kernel_lock)
        return dict(state, manifest=manifest, spec=manifest["spec"], can_resume=resumable)

    def list_runs(self) -> list[dict]:
        if not self.runs_root.exists():
            return []
        runs = []
        for directory in sorted(self.runs_root.iterdir(), reverse=True):
            if directory.is_dir() and (directory / "manifest.json").exists():
                try:
                    runs.append(self.load(directory.name))
                except (JobError, OSError, ValueError) as error:
                    runs.append({"run_id": directory.name, "state": "failed",
                                 "error": str(error), "result_path": None,
                                 "completed_parts": 0, "total_parts": 0})
        return runs

    def append_command(self, run_id: str, command: dict) -> None:
        global _journal_synced
        run, _ = self.paths(run_id)
        journal = run / "commands.jsonl"
        line = json.dumps(dict(command, recorded_at=utc_now()), ensure_ascii=False) + "\n"
        # Parallel parts journal from several threads, and the helpers of one job from several processes: one
        # whole line each.
        with _JOURNAL_LOCK, journal.open("ab", buffering=0) as stream:
            # Unbuffered: the file has the line now (MetaPool killed outright loses none), and it goes in one
            # write(2), which the kernel appends whole however long it is - a line written in pieces would have
            # another writer's line inside it.
            stream.write(line.encode("utf-8"))
            # a chunk of Greedy is two commands of a few hundredths of a second, and each waited for the disk. A
            # power loss may now take the last lines of a run that did not end; nothing but resources.json reads them.
            if (_journal_synced is None or _journal_synced[0] != journal
                    or time.monotonic() - _journal_synced[1] >= JOURNAL_SYNC_SECONDS):
                os.fsync(stream.fileno())
                _journal_synced = (journal, time.monotonic())

    def end_torn_journal(self, run_id: str) -> bool:
        """A run killed as it wrote can leave the journal ending inside a record, with no newline of its own: the
        next line would join that half record and the reader would lose both. Only the owner of the run ends such
        a tail, and only while it holds the lock - the helpers of a job append to the journal as it runs, and the
        end of a file they are appending to is seen page by page on Linux, so a newline put there from outside
        could land inside a line of theirs."""
        journal = self.paths(run_id)[0] / "commands.jsonl"
        try:
            size = journal.stat().st_size
            if not size:
                return False
            with journal.open("rb") as tail:
                tail.seek(size - 1)
                if tail.read(1) == b"\n":
                    return False
            with journal.open("ab", buffering=0) as stream:
                stream.write(b"\n")
        except OSError:
            return False        # a journal that cannot be read or written stops no analysis
        return True

    @contextmanager
    def acquire(self, run_id: str, wait: float = 1.0):
        """An exclusive OS lock owns execution; PID JSON is only diagnostic. `wait`: seconds to try for."""
        _, work = self.paths(run_id)
        lock = work / "active.lock"
        kernel_lock = work / "worker.lock"
        legacy = not kernel_lock.exists()
        if legacy and _owner_alive(lock):
            # An older version's worker holds this job by its own record alone. Refused before the lock
            # file is made: made first, it would say at the next try that this runtime locks jobs as this
            # version does, and that owner would be passed over.
            raise JobError("Analysis is already owned by a running worker")
        with exclusive_file(kernel_lock, wait):
            if lock.resolve().parent != work.resolve():
                raise JobError("Analysis lock escapes its workspace")
            if legacy and _owner_alive(lock):
                raise JobError("Analysis is already owned by a running worker")
            lock.mkdir(exist_ok=True)
            token = uuid.uuid4().hex
            try:
                atomic_json(lock / "owner.json", {"pid": os.getpid(), "token": token,
                                                  "created_at": utc_now()})
                self.end_torn_journal(run_id)   # under the lock: nobody else is appending to it
                yield
            finally:
                (lock / "owner.json").unlink(missing_ok=True)
                # An interrupted JSON write may leave a small temp record. It
                # cannot retain execution ownership after the OS lock closes.
                try:
                    lock.rmdir()
                except OSError:
                    pass
