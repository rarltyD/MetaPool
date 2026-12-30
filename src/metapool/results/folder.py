"""Copy one finished analysis into a user-chosen folder with a readable layout.

    MetaPool_<run_id>/
      README.txt        what is where
      krona.html        the Krona chart (if the analysis has one), for one click
      report/           MetaPool report: report.html, tables, ranks/, results.sqlite
      kaiju/            standard Kaiju files (kaiju.out, summaries, krona …)
      raw/              classification.tsv, reads.jsonl, summary.json, completion.json

The copy is assembled in a hidden sibling folder, every file is compared by
SHA-256 with its source, and only then renamed to its final name. An existing
folder is never replaced: a numbered name is chosen instead.

A complete folder (`complete=True`; an analysis in turns that keeps each turn's results only
in the chosen folder) holds every file of the results — what the layout above leaves out (Greedy's
greedy_best_scores.jsonl and greedy_coverage.jsonl) goes to raw/ too (`saved_name`) — so that it can
be checked against the job's certificate file by file (`verify_saved_folder`) and replace the
window's copy. A saved folder can be the source of another save as well.
"""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import shutil
from typing import Callable

from metapool.core.files import rename_new, with_lock_retry
from metapool.core.winpaths import io_path, public_path
from metapool.platform.unfinished import claimed

README = """MetaPool — results of analysis {run_id}
=============================================

krona.html   Interactive Krona chart (opens in a web browser, no internet needed).
report/      MetaPool report: report.html, taxa tables (taxa.tsv, taxa_detail.tsv),
             summaries by rank (ranks/*.tsv), read tables (objects.tsv/csv) and results.sqlite.
kaiju/       Standard Kaiju files: kaiju.out, kaiju.names.out, summary_<rank>.tsv,
             kaiju.krona and krona.html; see kaiju/README.txt.
raw/         Final classification and data for verification (completion.json holds SHA-256 sums;
             a folder that is the only copy of its results, from an analysis in turns, holds
             every file completion.json lists).
batch/       Sample batches only: taxa compared between samples (compare_*.tsv),
             kaiju2table over all samples and one Krona chart; see batch/README.txt.
samples/NN/  Sample batches only: the full result of each sample (report/, kaiju/).

Shares are shares of reads, not of cells. An R1/R2 pair counts as one object.
{missing}"""
NO_KAIJU = ("\nThis analysis has no kaiju/ folder: it was run by a runtime without the Kaiju helper "
            "programs and Krona. The MetaPool tables in report/ are complete.\n")
RAW = ("classification.tsv", "reads.jsonl", "summary.json", "completion.json", "resources.json")
# the folders of the results that keep their place in a saved folder; every other file goes to raw/
FOLDERS = ("report", "kaiju", "batch", "samples")


CHANGED = "The file {name} was changed after the analysis had ended; nothing was saved"


class SavedCopyError(ValueError):
    """A saved folder is not a whole copy of the results its job's certificate pins."""


def _sha(path: Path, check: Callable[[], None] | None = None) -> str:
    with path.open("rb") as stream:
        return _sha_stream(stream, check)


_BLOCK = 1 << 20       # read at a time
_CHECK_EVERY = 64      # blocks between two looks at Stop inside one file


def _sha_stream(stream, check: Callable[[], None] | None = None) -> str:
    digest = hashlib.sha256()
    for number, block in enumerate(iter(lambda: stream.read(_BLOCK), b""), 1):
        if check is not None and number % _CHECK_EVERY == 0:
            check()
        digest.update(block)
    return digest.hexdigest()


_KERNEL32 = None


def _open_held(path: Path):
    """`path` opened for reading. On Windows it is shared for reading only: while it is open no
    other program can write it, rename it or delete it (nor rename the folders it lies in). Linux
    has no such hold: there HeldFiles.recheck tells whether another program did."""
    if os.name != "nt":
        return open(path, "rb", buffering=0)
    global _KERNEL32
    import ctypes
    from ctypes import wintypes
    import msvcrt
    if _KERNEL32 is None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                         wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        _KERNEL32 = kernel32
    # GENERIC_READ, FILE_SHARE_READ, OPEN_EXISTING, a sequential read of the file itself (never a link's target)
    handle = _KERNEL32.CreateFileW(str(path), 0x80000000, 0x00000001, None, 3, 0x08000000 | 0x00200000, None)
    if handle is None or handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _KERNEL32.CloseHandle(handle)
        raise
    try:
        return io.FileIO(descriptor, "rb")
    except BaseException:
        # FileIO takes the descriptor only once it is made: close it here,
        # or the file would stay held until the window closes
        os.close(descriptor)
        raise


def _identity(stat: os.stat_result) -> tuple:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


class HeldFiles:
    """The files of a saved folder read whole before the window's copy of the same
    results is deleted, kept open until it is gone. On Windows no other program can change, rename
    or delete them meanwhile (`_open_held`); and `recheck`, just before the deletion, finds each one
    again by its name — the same file, size and time of change as when it was read. On Linux that last
    look is what a deletion rests on: a change that comes after it would have come after the deletion too."""

    def __init__(self):
        self._held = []     # (path, name, stream, identity by name, identity of the open file)

    def open(self, path: Path, name: str, check: Callable[[], None] | None = None):
        try:
            stream = with_lock_retry(lambda: _open_held(path), check_cancelled=check)
        except PermissionError as error:    # open for writing in another program, after the retries
            raise SavedCopyError("The file " + name + " of the saved copy is open in another program") from error
        try:
            # The file that is hashed is the one that is kept: the open file and the name must be the same file
            # (a rename between the opening and this line would hash one and keep the other).
            by_name, opened = _identity(os.stat(path)), _identity(os.fstat(stream.fileno()))
            if by_name != opened:
                raise SavedCopyError("The file " + name + " of the saved copy was replaced as it was opened")
            self._held.append((path, name, stream, by_name, opened))
        except BaseException:
            stream.close()
            raise
        return stream

    def recheck(self) -> None:
        for path, name, stream, by_name, opened in self._held:
            try:
                same = _identity(os.stat(path)) == by_name and _identity(os.fstat(stream.fileno())) == opened
            except OSError:
                same = False
            if not same:
                raise SavedCopyError("The saved copy changed while it was checked, in the file " + name)

    def close(self) -> None:
        for _, _, stream, _, _ in self._held:
            try:
                stream.close()
            except OSError:
                pass
        self._held.clear()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def saved_name(relative: str) -> str:
    """Where a file of the results (its path under results/, as the job's certificate names
    it) is in a saved folder: under report/, kaiju/, batch/ and samples/ as it is, anything else
    under raw/. Refuses a path that could leave the folder."""
    parts = relative.split("/")
    if (not relative or "\\" in relative or ":" in relative or any(part in {"", ".", ".."} for part in parts)
            or any(char in relative for char in "\0\r\n")):
        raise SavedCopyError("Invalid file name in the results: " + repr(relative))
    return relative if len(parts) > 1 and parts[0] in FOLDERS else "raw/" + relative


def _redirected(path: Path) -> bool:
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def is_saved_folder(results: Path) -> bool:
    """A folder save_results_folder wrote (its files under raw/), not the results of a job."""
    return not (results / "classification.tsv").exists() and (results / "raw" / "classification.tsv").is_file()


def is_result(path: str | Path) -> bool:
    """Whether a file is one of an analysis's, by where it lies: whatever is among the results of a job, and in a saved
    folder all but what somebody has put beside them."""
    path = io_path(path)
    for folder in list(path.parents)[:6]:
        if (folder / "completion.json").is_file():
            return True
        if (folder / "raw" / "completion.json").is_file():
            first, *deeper = (part.casefold() for part in path.relative_to(folder).parts)
            return first in (FOLDERS if deeper else ("readme.txt", "krona.html", "run_log.json", "run_log.txt"))
    return False


def _files(root: Path, prefix: str) -> list[tuple[Path, str]]:
    found = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError("Result folder contains a link: " + path.name)
        if path.is_file():
            found.append((path, prefix + path.relative_to(root).as_posix()))
    return found


def _plan(results: Path, *, complete: bool = False) -> list[tuple[Path, str]]:
    plan = []
    for folder in FOLDERS:
        if (results / folder).is_dir():
            plan += _files(results / folder, folder + "/")
    if is_saved_folder(results):
        # the results of a turn whose window copy was deleted open from their saved folder
        plan += _files(results / "raw", "raw/")
    else:
        for name in RAW:
            if (results / name).is_file():
                plan.append((results / name, "raw/" + name))
        if complete:
            # what the layout leaves out goes to raw/ as well (saved_name)
            for source, relative in _files(results, ""):
                if relative.split("/", 1)[0] not in FOLDERS and relative not in RAW:
                    plan.append((source, saved_name(relative)))
    chart = krona_chart(results)
    if chart is not None:
        plan.append((chart, "krona.html"))
    return plan


def folder_bytes(results: str | Path, *, complete: bool = False) -> int:
    """What save_results_folder writes for these results: the files of its plan (a block more each,
    for their last block and entry), the README and the run log (checked before a turn of an
    analysis in turns is saved)."""
    results = io_path(results).resolve(strict=True)
    return sum(source.stat().st_size + 4096 for source, _ in _plan(results, complete=complete)) + 1024 * 1024


def verify_saved_folder(folder: str | Path, inventory: dict, *, full: bool = True,
                        check: Callable[[], None] | None = None, hold: HeldFiles | None = None) -> int:
    """The saved folder holds every file of the results as the job's certificate pins them —
    `inventory`: {"results/<path>": {"sha256", "size_bytes"}} of the window's verified copy (other
    entries, the job's manifest and state, are not in the folder). Each file is read again from the
    folder now: its SHA-256 (`full`) or only its size (a quick look when the job list is read; the
    window reads it whole before it shows the result). The folder's own files (README, run log,
    krona.html) are not results. Returns the bytes checked; raises SavedCopyError naming the first
    file that is missing or differs. `hold` (with `full`): each file is read through a handle kept
    open in it — a check before the window's copy is deleted (HeldFiles)."""
    if hold is not None and not full:
        raise ValueError("Files are held only for a check of every byte")
    check = check or (lambda: None)
    root = io_path(folder)
    if _redirected(root) or not root.is_dir():
        raise SavedCopyError("The saved folder is missing: " + str(folder))
    total = 0
    for relative, pin in sorted(inventory.items()):
        if not relative.startswith("results/"):
            continue
        name = saved_name(relative.removeprefix("results/"))
        path = root.joinpath(*name.split("/"))
        check()
        # the file and the folders between it and the saved folder: no link or junction
        if any(_redirected(item) for item in [path, *path.parents][:name.count("/") + 1]) or not path.is_file():
            raise SavedCopyError("The saved copy lacks the file " + name)
        if hold is not None:
            stream = hold.open(path, name, check)
            same = os.fstat(stream.fileno()).st_size == pin["size_bytes"] and _sha_stream(stream, check) == pin["sha256"]
        else:
            same = path.stat().st_size == pin["size_bytes"] and (not full or _sha(path, check) == pin["sha256"])
        if not same:
            raise SavedCopyError("The saved copy differs from the job's certificate in the file " + name)
        total += pin["size_bytes"]
    return total


def settle_names(folder: str | Path) -> None:
    """On Linux: the names in a saved folder, and its own in the folder it lies in, are written through to the
    drive. Its files' bytes are already (`_copy_file`, `durable`), but a file's name is kept in its folder, and after a
    power failure a folder that is the only copy of its results must not be found without them. A file system that
    does not know how to do this for a folder is left as it is; a drive that could not take the names is an error."""
    if os.name == "nt":
        return
    root = Path(folder)
    for place in [Path(where) for where, _, _ in os.walk(root)] + [root.parent]:
        try:
            descriptor = os.open(place, os.O_RDONLY | os.O_DIRECTORY)
        except OSError:
            continue
        try:
            os.fsync(descriptor)
        except OSError as error:
            if error.errno in (errno.EIO, errno.ENOSPC, errno.EDQUOT):
                raise
        finally:
            os.close(descriptor)


def _copy_file(source: Path, target: Path, check: Callable[[], None], *, durable: bool = False) -> None:
    """A file copied in blocks, `check` asked every 16 MiB (a long file is not copied
    on one look at the drive — an analysis in turns stops a save that would take the drive of the
    Linux disk below its floor, and Stop works inside a large file). `durable`: written
    through to the drive before the copy is checked — a folder that is to be the only copy of its
    results is not read back from the write cache of the drive alone."""
    with source.open("rb") as stream, target.open("xb") as out:
        for number, block in enumerate(iter(lambda: stream.read(1024 * 1024), b""), 1):
            if number % 16 == 0:
                check()
            out.write(block)
        if durable:
            out.flush()
            os.fsync(out.fileno())


def krona_chart(results: Path) -> Path | None:
    """A batch has one chart with every sample; a single analysis its own."""
    for candidate in (results / "batch/krona.html", results / "kaiju/krona.html"):
        if candidate.is_file():
            return candidate
    return None


def check_folder_name(name: str) -> str:
    """The name in MetaPool_<name> is one plain folder name on Windows and Linux."""
    if (not isinstance(name, str) or not name.strip() or len(name) > 120 or name.strip(" .") != name
            or any(char in '\\/:*?"<>|' or ord(char) < 32 for char in name)):
        raise ValueError('A results folder name must be one plain name (no \\ / : * ? " < > |, '
                         'not empty, no leading/trailing dot or space, at most 120 characters)')
    return name


def _certificate(results: Path) -> dict[str, str] | None:
    """What the analysis said of its files when it ended, in its own certificate: {path in `results`: SHA-256}.
    None: a folder whose certificate names no files."""
    saved = is_saved_folder(results)
    path = results / "raw" / "completion.json" if saved else results / "completion.json"
    if not path.is_file():
        return None
    try:
        files = json.loads(path.read_text(encoding="utf-8")).get("files")
        return None if files is None else {(saved_name(name) if saved else name): pin["sha256"]
                                           for name, pin in files.items()}
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise SavedCopyError(CHANGED.format(name="completion.json")) from error


def save_results_folder(results: str | Path, parent: str | Path, run_id: str,
                        check_cancelled: Callable[[], None] | None = None,
                        certified: dict[str, str] | None = None, *, complete: bool = False,
                        claims: Path | None = None) -> Path:
    """MetaPool_<run_id> in parent: the results folder of a finished analysis, copied, checked, then renamed.

    Each copy is compared with what the completion certificate says of that file, not with the file as it is
    now: a table changed since in another program is not saved as the analysis's own. certified
    (`metapool export`): {path in the results folder: SHA-256}, the certificate as the caller has checked it; a file
    it does not list then refuses the save too. Without it the certificate among the results is read, and a file
    that is not in it (or a folder without one) is compared with its source. complete: every file of
    the results, also those the layout leaves out (under raw/). claims: where the folder is claimed until
    it has its name, so that one left half-made by a program killed meanwhile is found and deleted (platform/unfinished.py)."""
    check = check_cancelled or (lambda: None)
    check_folder_name(run_id)
    results = io_path(results).resolve(strict=True)
    parent = io_path(parent).resolve(strict=True)
    if not (results / "report").is_dir():
        raise ValueError('This is not the folder of a completed MetaPool analysis')
    if parent == results or parent.is_relative_to(results):
        raise ValueError('Choose a folder outside the analysis results')
    plan = _plan(results, complete=complete)
    if certified is not None:
        unlisted = sorted({source.relative_to(results).as_posix() for source, _ in plan} - set(certified))
        if unlisted:
            raise ValueError("The result has files its completion certificate does not list: "
                             + ", ".join(unlisted[:5]) + (" …" if len(unlisted) > 5 else ""))
    else:
        certified = _certificate(results)
    # A folder that cannot be listed gives no names and no error either (Path.rglob).
    planned = {source.relative_to(results).as_posix() for source, _ in plan}
    for name in sorted(certified or ()):
        if name not in planned and (complete or name in RAW or name.split("/", 1)[0] in FOLDERS):
            raise SavedCopyError(f"The results lack the file {name}, which the completion certificate lists; "
                                 "nothing was saved")
    with claimed(claims, parent / f".MetaPool_{run_id}.partial-{secrets.token_hex(6)}") as staging:
        return _save_whole(plan, results, parent, run_id, staging, certified, check, durable=complete)


def _save_whole(plan, results: Path, parent: Path, run_id: str, staging: Path, certified, check, *, durable: bool) -> Path:
    staging.mkdir()
    try:
        for source, relative in plan:
            check()
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            _copy_file(source, target, check, durable=durable)
        has_kaiju = (results / "kaiju").is_dir() or (results / "batch/kaiju_provenance.json").is_file()
        (staging / "README.txt").write_text(README.format(run_id=run_id, missing="" if has_kaiju else NO_KAIJU),
                                            encoding="utf-8", newline="\r\n")
        for source, relative in plan:
            check()
            pin = (certified or {}).get(source.relative_to(results).as_posix())
            copy = _sha(staging / relative, check)
            if copy != pin:
                original = _sha(source, check)
                if pin is not None and original != pin:
                    raise SavedCopyError(CHANGED.format(name=relative))
                if copy != original:
                    raise OSError("The copy differs from its source file: " + relative)
        for number in range(1, 100):
            final = parent / (f"MetaPool_{run_id}" if number == 1 else f"MetaPool_{run_id}_{number}")
            if final.exists():
                continue
            try:
                # fails rather than replacing an existing folder; a brief OneDrive or
                # scanner lock is waited out instead of deleting the finished copy
                with_lock_retry(lambda: rename_new(staging, final), check_cancelled=check)
            except FileExistsError:
                continue
            return public_path(final)
        raise FileExistsError('Too many results folders of this analysis in the selected place')
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
