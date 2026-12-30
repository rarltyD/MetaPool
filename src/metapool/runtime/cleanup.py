"""What analyses leave on MetaPool's Linux disk, and deleting what is no longer needed.

The window's «Debug…» (History tab) asks the worker for a survey and deletes only what the user picks:

- an analysis of this runtime that did not finish (failed, stopped, never started, or left «running» by a
  worker that is gone): its job folder, its work folder and the copies of its reads that no other
  unfinished analysis uses. A running analysis is never touched (its kernel lock is held), and a completed
  one is never deleted here: its results stay in Linux until the window has a verified copy («release»);
- the working files of a completed analysis: its work folder (the canonical reads, the output of each part,
  the checkpoints) is kept after it completes and nothing reads it again — the results, the configuration,
  the certificate and the logs are in its job folder, which stays whole, so the window can still fetch and
  open the results;
- leftovers: a job folder without its configuration, a work folder without its job, a deletion that was
  cut short;
- the analyses of another runtime of the same Linux account. Every update makes a new runtime and moves the
  databases there (scripts/install_new_pc.py); the old runtime keeps its jobs, its work and the copies of
  their reads, and no window lists them any more. Only its `runs`, `work` and `imports` go: its databases
  and its program files stay. Refused while a worker uses that runtime, while the MetaPool command line or
  a database builder runs;
- copies of reads that no unfinished analysis needs (the worker otherwise sweeps them a day after their last
  use). Refused while another MetaPool process runs: it may be about to use one.

What is deleted is first renamed into a hidden folder of the same runtime, so it leaves the job list at
once and a deletion that is cut short is finished the next time («a deletion that was cut short»). If
something cannot be renamed, what was renamed goes back and nothing is deleted.

Sizes are what the files hold on disk (st_blocks), read without following links; in a survey a file with
several links counts once, and a deletion counts a file only once every link it has is gone. Nothing here
gives space back to Windows: the Linux disk's file keeps its size until it is compacted
(platform/compact.py).

A job's folders are taken by their names, a link there is refused; a job whose
folder holds a completion certificate or a release record is never deleted whole, whatever its state says;
an older runtime is refused while any of its jobs holds its lock, however that job was started; copies of
reads are deleted only under the runtime's lock for them (store.imports_lock)."""
from __future__ import annotations

from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import shutil
import stat
import time
import uuid

from .store import JobError, RunStore, exclusive_file, file_lock_busy, imports_lock

RUNTIME_PREFIX = "metapool-wsl-runtime-v"
TRASH = ".cleanup-trash"
LOCK_NAMES = frozenset({"worker.lock", "active.lock"})
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
IMPORT_ID = re.compile(r"[0-9a-f]{64}")
ANALYSIS_DATA = ("runs", "work", "imports", TRASH)
WORKER = b"metapool.runtime.wsl_worker"
COMMAND_LINE = (b"metapool.cli", b"metapool.cleaner", b"metacleaner", b"metapool.genus", b"metagenus")
# the program or the script an interpreter runs: scripts/metapool, the console script of pyproject.toml
LAUNCHERS = (b"metapool",)
# the database builders that scripts/move_databases_linux.py waits for (an update or a detach does too)
BUILDERS = (b"build_nr_euk", b"build_viruses", b"nr_euk_from_fmi", b"import_kaiju_index", b"convert_database",
            b"check_last_letter", b"kaiju-mkbwt", b"kaiju-mkfmi", b"kaiju-convertNR")
ERROR_CHARS = 240
# A job folder this young may still be being made (store.create writes the folder, then the configuration;
# a window or the command line creates a job, then starts it): it is shown, never offered for deletion.
FRESH_SECONDS = 600

COMPLETED_REFUSED = ("A completed analysis is not deleted here: its Linux copy is freed once the window holds a "
                     "verified copy of its results")
OTHERS_RUNNING = ("Another MetaPool window, the MetaPool command line or a database build is running; close it, "
                  "then delete again")
UNREADABLE_JOB = "A job of this runtime cannot be read, so no copy of reads is deleted; delete that job first"
BEING_CREATED = "This analysis was created a few minutes ago and may be about to start; try again later"
NOT_COMPLETED = "Only a completed analysis has working files to free; this one did not complete"
RELEASE_RECORD = "release.json"        # wsl_worker.RELEASE_RECORD
NO_RUNTIME = "There is no runtime {name}"
RUNTIME_IN_USE = "A MetaPool window is connected to {name}; close it, then delete again"
NEWER_RUNTIME = ("{name} is newer than the runtime this window uses: a newer MetaPool works there. Delete its "
                 "analyses from that MetaPool")
LINKED_JOB = "This job's folder is a link or not a folder; nothing was deleted"
RUNNING_THERE = "An analysis is running in {name}; let it end, then delete again"
COPIES_BUSY = ("A copy of reads is being taken for a new analysis right now; delete the copies of reads again in a "
               "moment")
NOTHING_DELETED = "Nothing was deleted: {error}"
NOT_PUT_BACK = ("A deletion failed and part of it could not be put back ({error}); that part is under «Deletions cut "
                "short»")
PARTIAL = "Moved to «Deletions cut short», but not all of it was deleted ({error}); delete «Deletions cut short» to finish"


class CleanupError(RuntimeError):
    pass


class PartialDeletion(CleanupError):
    """Part of an item was deleted and part was not: `freed` is what went (it is reported, not lost)."""

    def __init__(self, message: str, freed: int):
        super().__init__(message)
        self.freed = freed


def runtime_number(path: Path) -> int | None:
    suffix = path.name[len(RUNTIME_PREFIX):]
    return int(suffix) if path.name.startswith(RUNTIME_PREFIX) and suffix.isdigit() else None


def held(info: os.stat_result) -> int:
    """Bytes a file holds on disk: its blocks where the system says (a sparse file holds less than its length)."""
    blocks = getattr(info, "st_blocks", None)
    return blocks * 512 if blocks is not None else info.st_size


def _files(path, check=None):
    """os.lstat of every file under `path` (or of `path`, a file); links are not followed, unreadable
    entries are skipped."""
    steps, stack = 0, [os.fspath(path)]
    while stack:
        steps += 1
        if check is not None and steps % 1024 == 0:
            check()             # a stop reaches a survey of a large folder (wsl_worker.check_operation)
        current = stack.pop()
        try:
            info = os.lstat(current)
        except OSError:
            continue
        if stat.S_ISLNK(info.st_mode):
            continue
        if stat.S_ISDIR(info.st_mode):
            try:
                with os.scandir(current) as entries:
                    stack.extend(entry.path for entry in entries)
            except OSError:
                pass
            continue
        yield info


def tree_bytes(path, seen: set | None = None, check=None) -> int:
    """What the files under `path` hold; links are not followed, unreadable entries are skipped. `seen`
    (device, inode) pairs make a file with several links count once across calls."""
    seen = set() if seen is None else seen
    total = 0
    for info in _files(path, check):
        if info.st_nlink > 1 and info.st_ino:
            key = (info.st_dev, info.st_ino)
            if key in seen:
                continue
            seen.add(key)
        total += held(info)
    return total


def freed_bytes(path, check=None) -> int:
    """What deleting `path` gives back: a file with several links counts only when every one of its links is
    under `path` — one also linked from elsewhere keeps its blocks, and one linked twice inside counts once."""
    total, links = 0, {}
    for info in _files(path, check):
        if info.st_nlink > 1 and info.st_ino:
            key = (info.st_dev, info.st_ino)
            count, size, nlink = links.get(key, (0, held(info), info.st_nlink))
            links[key] = (count + 1, size, nlink)
        else:
            total += held(info)
    return total + sum(size for count, size, nlink in links.values() if count >= nlink)


def processes(user_id: int | None = None, proc: Path = Path("/proc")) -> list[tuple[int, list[bytes]]]:
    """(pid, command line) of the processes this account can read, this one left out; with `user_id` only that
    account's: on Linux itself what others run on a shared server uses nothing of this account's."""
    found, own = [], os.getpid()
    for entry in proc.iterdir() if proc.is_dir() else []:
        if not entry.name.isdigit() or int(entry.name) == own:
            continue
        try:
            if user_id is not None and entry.stat().st_uid != user_id:
                continue
            parts = [part for part in (entry / "cmdline").read_bytes().split(b"\0") if part]
        except OSError:
            continue
        if parts:
            found.append((int(entry.name), parts))
    return found


def workers_of(listing, root: Path) -> list[int]:
    """Workers started for `root` (their --root names it)."""
    wanted = os.fsencode(str(root))
    found = []
    for pid, parts in listing:
        if any(WORKER in part for part in parts):
            for index, part in enumerate(parts[:-1]):
                if part == b"--root" and parts[index + 1].rstrip(b"/") == wanted.rstrip(b"/"):
                    found.append(pid)
                    break
    return found


def _command_line(parts) -> bool:
    """The MetaPool command line, MetaCleaner or MetaGenus, however it was started: `-m metapool.cli`, scripts/metapool, or
    the console scripts `metapool`, `metacleaner` and `metagenus` of pyproject.toml, as a program or run by an interpreter. A
    folder of that name given by its full path (the Linux account's home, /home/metapool) is no program; a bare
    name is (a console script found on PATH), whatever folders the worker's own folder holds."""
    return (any(name in part for part in parts for name in COMMAND_LINE)
            or any(os.path.basename(part) in LAUNCHERS and not (os.path.isabs(part) and os.path.isdir(part))
                   for part in parts[:2]))


def metapool_processes(listing) -> list[int]:
    """Every other worker, the command line, MetaCleaner and MetaGenus: they may write analyses or take copies of reads."""
    return [pid for pid, parts in listing if any(WORKER in part for part in parts) or _command_line(parts)]


def builders(listing) -> list[int]:
    return [pid for pid, parts in listing if any(name in part for part in parts for name in BUILDERS)]


def _short(text) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= ERROR_CHARS else text[:ERROR_CHARS - 1] + "…"


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _imports_of(manifest) -> set[str]:
    names = set()
    for pin in (manifest.get("inputs") or {}).values() if isinstance(manifest, dict) else []:
        if isinstance(pin, dict) and isinstance(pin.get("path"), str):
            names.add(Path(pin["path"]).parent.name)
    return names


def live_imports(store: RunStore) -> set[str] | None:
    """Copies of reads that an analysis which has not completed still needs; None when a job cannot be
    read (its reads might be any of them). The worker's import sweep and release keep the same rule."""
    live = set()
    for state_path in store.runs_root.glob("*/state.json") if store.runs_root.is_dir() else []:
        try:
            if _read_json(state_path).get("state") == "completed":
                continue
            live |= _imports_of(_read_json(state_path.parent / "manifest.json"))
        except (OSError, ValueError, TypeError, AttributeError):
            return None
    return live


def _import_entries(store: RunStore):
    folder = store.project_root / "imports"
    if folder.is_symlink():     # not this runtime's own folder: what is in it is nobody's to count or delete here
        return
    for entry in sorted(folder.iterdir()) if folder.is_dir() else []:
        if entry.is_symlink() or not entry.is_dir():
            continue
        if IMPORT_ID.fullmatch(entry.name) or entry.name.startswith(".importing-"):
            yield entry


def _fresh(run: Path, now: float | None = None) -> bool:
    """A job folder changed in the last FRESH_SECONDS (its state, else the folder itself)."""
    now = time.time() if now is None else now
    for path in (run / "state.json", run):
        try:
            return now - path.stat().st_mtime < FRESH_SECONDS
        except OSError:
            continue
    return False


def _names(folder: Path) -> list[str]:
    if not folder.is_dir():
        return []
    return sorted(entry.name for entry in folder.iterdir()
                  if RUN_ID.fullmatch(entry.name) and entry.is_dir() and not entry.is_symlink())


def survey(store: RunStore, *, check=None) -> dict:
    """This runtime's analyses with what each holds, newest first, and the copies of reads.

    Every item: id, kind — «unfinished» (deletable), «running» (its lock is held, or it is being made),
    «finished» or «released» (completed: only its working files can go), «leftover» (deletable), «kept» (its
    folder says it completed — a certificate or a release record — though its state does not: not deleted) —
    state,
    bytes (what deleting it frees, about: its folders and the copies of reads only it uses; for a completed
    one, its working files), results_bytes (a completed one: its results, which stay), and what the window
    shows: mode, samples, created_at, error, turn (a job of an analysis in turns)."""
    seen = set()
    runs_root, work_root = store.runs_root, store.work_root
    jobs = _names(runs_root)
    records, uses = {}, {}
    for run_id in jobs:
        if not (runs_root / run_id / "manifest.json").exists():
            records[run_id] = None
            continue
        try:
            record = store.load(run_id)
        except (JobError, OSError, ValueError, KeyError, TypeError) as error:
            records[run_id] = {"run_id": run_id, "state": "damaged", "error": str(error), "damaged": True}
            continue
        records[run_id] = record
        if record.get("state") != "completed":
            for name in _imports_of(record.get("manifest")):
                uses.setdefault(name, set()).add(run_id)
    imports_root = store.project_root / "imports"
    sizes = {entry.name: tree_bytes(entry, seen, check) for entry in _import_entries(store)}
    items = []
    for run_id in sorted(jobs, reverse=True):
        run, work = runs_root / run_id, work_root / run_id
        record = records[run_id]
        if record is None:
            fresh, kept = _fresh(run), _results_kept(run)
            items.append({"id": run_id, "kind": "running" if fresh else "kept" if kept else "leftover", "state": None,
                          "note": "being created" if fresh else "has results" if kept else "no configuration",
                          "bytes": tree_bytes(run, seen, check) + tree_bytes(work, seen, check)})
            continue
        manifest = record.get("manifest") if isinstance(record.get("manifest"), dict) else {}
        spec = manifest.get("spec") if isinstance(manifest.get("spec"), dict) else {}
        profile = spec.get("profile") if isinstance(spec.get("profile"), dict) else {}
        item = {"id": run_id, "state": record.get("state"),
                # what the History tab shows of a job (gui/app.py history_mode)
                "spec": {"mode": spec.get("mode"), "profile": {"mode": profile.get("mode")}} if spec else {},
                "samples": 1 + len(spec.get("extra_samples") or ()) if spec else None,
                "created_at": manifest.get("created_at"), "turn": bool(manifest.get("request_key")),
                "error": _short(record["error"]) if record.get("error") else None}
        if record.get("state") == "completed":
            released = bool(record.get("released")) or (run / RELEASE_RECORD).exists()
            # what delete_finished_work frees: the work folder but its locks
            working = sum(tree_bytes(entry, seen, check) for entry in sorted(work.iterdir())
                          if entry.name not in LOCK_NAMES) if work.is_dir() and not work.is_symlink() else 0
            item.update(kind="released" if released else "finished", bytes=working,
                        results_bytes=tree_bytes(run / "results", seen, check))
        else:
            running = not record.get("damaged") and not record.get("can_resume", False)
            starting = record.get("state") == "prepared" and _fresh(run)
            # a certificate or a release record with a state that says otherwise (a stop between the
            # two writes, a damaged state): its results may be whole, so it is never deleted whole here
            kept = not (running or starting) and _results_kept(run)
            only = sum(size for name, size in sizes.items() if uses.get(name) == {run_id})
            item.update(kind="running" if running or starting else "kept" if kept else "unfinished",
                        bytes=tree_bytes(run, seen, check) + tree_bytes(work, seen, check) + only)
            if kept:
                item["note"] = "has results"
            elif record.get("damaged"):
                item["note"] = "damaged"
            elif starting and not running:
                item["note"] = "being created"
        items.append(item)
    for run_id in _names(work_root):
        if run_id not in records:
            items.append({"id": run_id, "kind": "leftover", "state": None, "note": "work folder without its job",
                          "bytes": tree_bytes(work_root / run_id, seen, check)})
    trash = store.project_root / TRASH
    trash_bytes = tree_bytes(trash, seen, check) if trash.is_dir() and not trash.is_symlink() else None
    live = live_imports(store)
    free = None if live is None else sum(size for name, size in sizes.items() if name not in live)
    caches = sum(tree_bytes(entry, seen, check) for entry in sorted(work_root.iterdir())
                 if entry.name.startswith("_")) if work_root.is_dir() else 0
    return {"items": items, "trash_bytes": trash_bytes,
            "imports": {"bytes": sum(sizes.values()), "count": len(sizes), "free_bytes": free,
                        "folder": str(imports_root)},
            "caches_bytes": caches}


def other_runtimes(root: Path, listing, *, check=None) -> list[dict]:
    """The other runtimes of this Linux account: what their analyses hold and what keeps them."""
    root = Path(root)
    own = runtime_number(root)
    found = []
    for path in sorted(root.parent.glob(RUNTIME_PREFIX + "*"), key=lambda item: runtime_number(item) or -1):
        number = runtime_number(path)
        if number is None or path == root or path.is_symlink() or not path.is_dir():
            continue
        unfinished = finished = 0
        for state_path in (path / "runs").glob("*/state.json") if (path / "runs").is_dir() else []:
            try:
                completed = _read_json(state_path).get("state") == "completed"
            except (OSError, ValueError, AttributeError):
                completed = False
            finished, unfinished = finished + completed, unfinished + (not completed)
        seen = set()
        data = sum(tree_bytes(path / name, seen, check) for name in ANALYSIS_DATA
                   if (path / name).is_dir() and not (path / name).is_symlink())
        databases = sorted(package.name for package in (path / "databases").iterdir()
                           if not package.name.startswith(".") and (package / "database.json").is_file()) \
            if (path / "databases").is_dir() else []
        found.append({"number": number, "root": str(path), "bytes": data, "unfinished": unfinished,
                      "finished": finished, "databases": databases[:20],
                      "in_use": bool(workers_of(listing, path)),
                      "newer": own is not None and number > own})
    return found


def _drop_empty(holder: Path) -> None:
    """A holder that a deletion which did not happen left empty, and the hidden folder if it is empty too."""
    for folder in (holder / "work", holder, holder.parent):
        try:
            folder.rmdir()
        except OSError:
            pass


def _holder(root: Path, label: str, *, work: bool = False) -> Path:
    """A new folder in the hidden folder of deletions (and its `work`), made before anything moves into it."""
    holder = root / TRASH / f"{label}-{uuid.uuid4().hex[:12]}"
    try:
        holder.mkdir(parents=True)
        if work:
            (holder / "work").mkdir()
    except OSError as error:
        _drop_empty(holder)
        raise CleanupError(NOTHING_DELETED.format(error=_short(error))) from error
    return holder


def _stage(holder: Path, moves) -> None:
    """Renames each (source, target) into `holder`. When one cannot be renamed, what was renamed goes back and
    nothing is deleted: a deletion that fails on the way never leaves a job half moved."""
    done = []
    try:
        for source, target in moves:
            os.rename(source, target)
            done.append((source, target))
    except OSError as error:
        try:
            for source, target in reversed(done):
                os.rename(target, source)
        except OSError as again:
            raise CleanupError(NOT_PUT_BACK.format(error=_short(again))) from error
        _drop_empty(holder)
        raise CleanupError(NOTHING_DELETED.format(error=_short(error))) from error


def _remove(path: Path) -> int:
    """Deletes a folder or file that is no longer anyone's, and says what that freed. A hidden folder of
    deletions left empty goes too. A deletion that stops part way says what it freed (PartialDeletion)."""
    if path.is_symlink():
        path.unlink()
        return 0
    if not path.exists():
        return 0
    freed = freed_bytes(path)
    try:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    except OSError as error:
        left = freed_bytes(path) if os.path.lexists(path) else 0
        raise PartialDeletion(PARTIAL.format(error=_short(error)), max(0, freed - left)) from error
    if path.parent.name == TRASH:
        try:
            path.parent.rmdir()
        except OSError:
            pass            # another deletion's holder is still in it
    return freed


def _discard(path: Path, root: Path, label: str) -> int:
    """Renames `path` into the hidden folder of deletions of `root`, then deletes it there: a deletion cut short
    never leaves part of it where it was (a copy of reads that looks whole, say)."""
    holder = _holder(root, label)
    _stage(holder, [(path, holder / path.name)])
    return _remove(holder)


LOCK_FILES = ("worker.lock", "active.lock/owner.json")


def _lock_bytes(work: Path) -> int:
    """What a work folder's lock files hold, read before a deletion takes the lock: store.acquire writes
    active.lock/owner.json anew and removes it when it lets go, so afterwards the old one cannot be counted."""
    total = 0
    for name in LOCK_FILES:
        try:
            total += held(os.lstat(work / name))
        except OSError:
            pass
    return total


def _drop_lock_files(work: Path) -> None:
    """The lock files of a work folder whose job is gone (a lock is left while held: store.acquire)."""
    for name in LOCK_FILES:
        try:
            (work / name).unlink()
        except OSError:
            pass
    for folder in (work / "active.lock", work):
        try:
            folder.rmdir()
        except OSError:
            pass    # something new is in it: it is listed as a leftover next time


def _job_paths(store: RunStore, run_id: str) -> tuple[Path, Path]:
    """A job's two folders by their own names, not followed. A link there is refused: `runs/A` linked to
    `runs/B` would otherwise move B, without B's lock, while B runs."""
    run, work = store.runs_root / run_id, store.work_root / run_id
    if RUN_ID.fullmatch(run_id) and any(path.is_symlink() or (os.path.lexists(path) and not path.is_dir()) for path in (run, work)):
        raise CleanupError(LINKED_JOB)
    store.paths(run_id)                     # the store's own rules for a job's name and folders
    return run, work


def _results_kept(run: Path) -> bool:
    """A job that completed, or whose folder says it did though its state does not: a completion certificate
    or a release record. Such a job is never deleted whole here."""
    try:
        if _read_json(run / "state.json").get("state") == "completed":
            return True
    except (OSError, ValueError, AttributeError):
        pass
    return any(os.path.lexists(path) for path in (run / "results" / "completion.json", run / RELEASE_RECORD))


def _refuse_run(run: Path) -> None:
    """A completed job is not deleted here, nor one that may be about to start."""
    if _results_kept(run):
        raise CleanupError(COMPLETED_REFUSED)
    try:
        state = _read_json(run / "state.json").get("state")
    except (OSError, ValueError, AttributeError):
        state = None
    if state in {None, "prepared"} and _fresh(run):
        raise CleanupError(BEING_CREATED)


def delete_run(store: RunStore, run_id: str) -> int:
    """An analysis of this runtime that did not finish, or a job folder without its configuration."""
    run, work = _job_paths(store, run_id)
    if not os.path.lexists(run):
        return delete_orphan_work(store, run_id)
    mine, created = set(), None
    try:
        mine = _imports_of(_read_json(run / "manifest.json"))
        created = (run / "manifest.json").stat().st_mtime
    except (OSError, ValueError, TypeError, AttributeError):
        pass                # a job without a readable configuration has no copies of reads of its own
    _refuse_run(run)        # asked before the lock too: taking it would create a lock file a new job lacks
    owned = work.is_dir()
    locks = _lock_bytes(work) if owned else 0
    lock = store.acquire(run_id) if owned else _no_lock()
    with lock:              # held by a running job: JobError, and nothing is touched
        _refuse_run(run)    # and again under it: the job may have moved on meanwhile
        holder = _holder(store.project_root, run_id, work=owned)
        moves = [(run, holder / "run")]         # from here the job is gone from every list
        if owned:
            moves += [(entry, holder / "work" / entry.name) for entry in sorted(work.iterdir())
                      if entry.name not in LOCK_NAMES]
        _stage(holder, moves)
    _drop_lock_files(work)
    try:
        freed = locks + _remove(holder)
    except PartialDeletion as error:
        error.freed += locks
        raise
    return freed + _drop_imports(store, mine, created)


def delete_finished_work(store: RunStore, run_id: str) -> int:
    """The working files of a completed analysis; its job folder (results, configuration, certificate,
    logs) stays whole. The locks stay too: one is unlinked only once no job can take it (release_run)."""
    run, work = _job_paths(store, run_id)
    if not run.is_dir() or not work.is_dir():
        return 0
    if store.load(run_id).get("state") != "completed":      # refused before the lock: nothing is touched
        raise CleanupError(NOT_COMPLETED)
    with store.acquire(run_id):      # held by a running job: JobError, and nothing is touched
        if store.load(run_id).get("state") != "completed":
            raise CleanupError(NOT_COMPLETED)
        entries = [entry for entry in sorted(work.iterdir()) if entry.name not in LOCK_NAMES]
        if not entries:
            return 0
        holder = _holder(store.project_root, run_id + "-work")
        _stage(holder, [(entry, holder / entry.name) for entry in entries])
    return _remove(holder)


class _no_lock:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def delete_orphan_work(store: RunStore, run_id: str) -> int:
    """A work folder whose job folder is gone (a create or a deletion that was cut short)."""
    run, work = _job_paths(store, run_id)
    if os.path.lexists(run):
        raise CleanupError("This work folder belongs to a job; delete the job instead")
    if not work.is_dir():
        return 0
    if any((work / name).is_symlink() for name in LOCK_NAMES):
        raise CleanupError(LINKED_JOB)      # `active.lock` linked elsewhere: its owner.json is not ours to unlink
    lock, locks = work / "worker.lock", _lock_bytes(work)
    with (exclusive_file(lock) if lock.is_file() else _no_lock()):
        holder = _holder(store.project_root, run_id, work=True)
        _stage(holder, [(entry, holder / "work" / entry.name) for entry in sorted(work.iterdir())
                        if entry.name not in LOCK_NAMES])
    _drop_lock_files(work)
    try:
        return locks + _remove(holder)
    except PartialDeletion as error:
        error.freed += locks
        raise


def _drop_imports(store: RunStore, mine: set[str], created: float | None) -> int:
    """The copies of reads of a deleted job that no other unfinished job uses. Under the runtime's lock for
    copies (store.imports_lock), so no job being made in another process names one meanwhile; while one is,
    they all stay and are offered as free copies next time. A copy touched after the deleted job was made
    stays too (wsl_worker._import_input touches what it takes)."""
    if not mine or created is None:
        return 0
    with imports_lock(store.project_root, exclusive=True) as taken:
        if not taken:
            return 0
        live = live_imports(store)
        if live is None:
            return 0
        imports = store.project_root / "imports"
        if imports.is_symlink():    # as in the survey: a link in its place is not this runtime's folder
            return 0
        freed = 0
        for name in sorted(mine - live):
            entry = imports / name
            if not (IMPORT_ID.fullmatch(name) and entry.is_dir() and not entry.is_symlink()
                    and entry.resolve().parent == imports.resolve()):
                continue
            try:
                if entry.stat().st_mtime > created:
                    continue
                freed += _discard(entry, store.project_root, "import")
            except PartialDeletion as error:
                freed += error.freed            # the rest is under «Deletions cut short»
            except (OSError, CleanupError):
                continue                        # it stays a free copy, offered next time
        return freed


def delete_trash(store: RunStore) -> int:
    """What earlier deletions left in the hidden folder (they were cut short)."""
    trash = store.project_root / TRASH
    if trash.is_symlink():
        raise CleanupError("The hidden folder of deletions is a link; nothing was deleted")
    return _remove(trash) if trash.is_dir() else 0


def delete_free_imports(store: RunStore, listing) -> int:
    """Copies of reads that no unfinished analysis needs, at once rather than a day after their last use."""
    if metapool_processes(listing) or builders(listing):
        raise CleanupError(OTHERS_RUNNING)
    with imports_lock(store.project_root, exclusive=True) as taken:
        if not taken:
            raise CleanupError(COPIES_BUSY)
        live = live_imports(store)
        if live is None:
            raise CleanupError(UNREADABLE_JOB)
        freed, problem = 0, None
        for entry in list(_import_entries(store)):
            if entry.name in live:
                continue
            try:
                freed += _discard(entry, store.project_root, "import")
            except PartialDeletion as error:
                freed, problem = freed + error.freed, problem or error
            except (OSError, CleanupError) as error:
                problem = problem or error
        if problem is not None:         # what went is reported with what did not
            raise PartialDeletion(str(problem), freed)
        return freed


def delete_runtime_analyses(own_root: Path, number: int, listing) -> int:
    """The analyses of another runtime of this account: its runs, work and imports (and an earlier deletion
    cut short). Its databases and program files stay."""
    own_root = Path(own_root)
    if type(number) is not int or number < 0:
        raise CleanupError("Invalid runtime number")
    path = own_root.parent / f"{RUNTIME_PREFIX}{number}"
    if path == own_root or runtime_number(own_root) == number:
        raise CleanupError("This is the runtime the window uses; delete its analyses one by one")
    if path.is_symlink() or not path.is_dir():
        raise CleanupError(NO_RUNTIME.format(name=path.name))
    own = runtime_number(own_root)
    if own is not None and number > own:
        raise CleanupError(NEWER_RUNTIME.format(name=path.name))
    if workers_of(listing, path):
        raise CleanupError(RUNTIME_IN_USE.format(name=path.name))
    if [pid for pid in metapool_processes(listing) if pid not in workers_of(listing, own_root)] or builders(listing):
        raise CleanupError(OTHERS_RUNNING)
    # a job running there holds its kernel lock, whatever started it (a window, the command line in
    # any form): refused, and nothing is touched. The locks of the others are held until their folders are
    # gone, so that none is resumed meanwhile, and the lock of the copies of reads, so that none is made
    work_root = path / "work"
    with ExitStack() as held:
        for entry in sorted(work_root.iterdir()) if work_root.is_dir() and not work_root.is_symlink() else []:
            lock = entry / "worker.lock"
            if entry.is_symlink() or not entry.is_dir() or lock.is_symlink():
                continue
            # An analysis that was made and never begun has no lock yet: it is made here, for the same reason.
            begun = lock.exists() or (entry / "active.lock").exists() or not (path / "runs" / entry.name).is_dir()
            if begun and not lock.is_file():
                continue        # a folder the analyses share
            if begun and file_lock_busy(lock):
                raise CleanupError(RUNNING_THERE.format(name=path.name))
            if os.name != "nt":         # Windows (the unit tests) moves no folder with an open file in it
                held.enter_context(exclusive_file(lock))
        names = [name for name in ("runs", "work", "imports") if (path / name).is_dir() and not (path / name).is_symlink()]
        if names:
            if not held.enter_context(imports_lock(path, exclusive=True)):
                raise CleanupError(RUNNING_THERE.format(name=path.name))
            holder = _holder(path, "analyses")
            _stage(holder, [(path / name, holder / name) for name in names])
    trash = path / TRASH
    return _remove(trash) if trash.is_dir() and not trash.is_symlink() else 0
