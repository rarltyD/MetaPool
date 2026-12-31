"""Folders under a name of their own until they are whole, each as large as what it holds: the window's copy of an analysis's
results while it comes from Linux (`.<run>.transfer-…`), a results folder while it is saved (`.MetaPool_<run>.partial-…`),
MetaCleaner's cleaned reads and host database (`.….cleaning-…`, `.….building-…`), trimmed reads (`.….trimming-…`), a ready index
copied in (`.….importing-…`).

A failure or Stop deletes such a folder. A program that is killed, or a computer switched off, cannot. So its maker claims
it before it makes it: a file in the claims folder, named by the digits at the end of the folder's name, says where the folder
is and stays locked for as long as the maker lives (the system lets the lock go with the process). `sweep` deletes what dead
makers left: never a folder whose claim is held, nor one whose name is not of this form.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager, suppress
import os
from pathlib import Path
import re
import shutil
import time
from typing import Iterable

from metapool.core.winpaths import io_path
from metapool.runtime.store import JobError, exclusive_file

FOLDER = ("work", "_unfinished")    # in a runtime's work folder a name without «_» would be a job's
NAME = re.compile(r"\.[^/\\]{1,240}\.(?:transfer|partial|cleaning|building|trimming|importing)-([0-9a-f]{8,32})")
_ALL = "claims.lock"                # held for an instant: while a claim is made, and while a sweep looks
_DAY = 86400.0


def claims_of(root: str | Path) -> Path:
    """The claims folder of a MetaPool folder (the windows' programs) or of a runtime."""
    return io_path(Path(root).joinpath(*FOLDER))


@contextmanager
def claimed(claims: Path | None, folder: Path):
    """`folder`, not made yet, is this process's until the block ends: make it, and rename or delete it, inside. One that is there
    after the block was left on purpose. A claim that cannot be made is done without: the folder is only not swept then."""
    with ExitStack() as held:
        if claims is not None:
            with suppress(OSError, JobError):
                _claim(claims, folder, held)
        yield folder


def _claim(claims: Path, folder: Path, held: ExitStack) -> None:
    named = NAME.fullmatch(folder.name)
    if named is None or not claims.parents[1].is_dir():
        return
    claims.mkdir(parents=True, exist_ok=True)
    note = claims / (named[1] + ".claim")
    with exclusive_file(claims / _ALL, wait=30.0):
        if note.exists():
            return
        held.callback(_forget, note)
        held.enter_context(exclusive_file(note))
        held.callback(_empty, note)         # before the lock goes: a folder left on purpose is nobody's to delete
        with note.open("ab") as stream:     # the lock is on the first byte, which on Windows nobody else can read then
            stream.write(str(folder.absolute()).encode("utf-8", "surrogatepass"))


def _empty(note: Path) -> None:
    with suppress(OSError):
        os.truncate(note, 1)


def _forget(note: Path) -> None:
    with suppress(OSError):         # another program looks at it now: the next sweep takes it
        note.unlink(missing_ok=True)


def _left(note: Path) -> Path | None:
    """The folder a claim names, once its maker is dead; None: it lives, or the claim says nothing."""
    try:
        with exclusive_file(note):
            with note.open("rb", buffering=0) as stream:
                stream.seek(1)
                folder = Path(stream.read(1 << 16).decode("utf-8", "surrogatepass"))
    except JobError:
        return None
    named = NAME.fullmatch(folder.name)
    if named is None or named[1] + ".claim" != note.name or not folder.is_absolute():
        _forget(note)
        return None
    return folder


def sweep(claims: Path | None, caches: Iterable[Path] = ()) -> int:
    """Deletes what dead makers left; the number of folders deleted. `caches`: folders where every `.<run>.transfer-…` is of
    this kind; one there that nobody claimed goes too once it is a day old. What cannot be deleted now is left for the next time."""
    dead, known = [], set()
    try:
        if claims is not None and claims.is_dir():
            with exclusive_file(claims / _ALL):
                for note in sorted(claims.glob("*.claim")):
                    known.add(note.stem)
                    with suppress(OSError, ValueError):
                        folder = _left(note)
                        if folder is not None:
                            dead.append((note, folder))
        for folder in [folder for cache in caches for folder in sorted(cache.glob(".*.transfer-*"))]:
            named = NAME.fullmatch(folder.name)
            if named and named[1] not in known and time.time() - folder.stat().st_mtime > _DAY:
                dead.append((None, folder))
    except (OSError, JobError):             # JobError: another program claims or looks now
        return 0
    deleted = 0
    for note, folder in dead:
        with suppress(OSError):
            place = io_path(folder)
            if not place.parent.is_dir():
                continue                    # its drive is not here now
            if place.is_dir() and not place.is_symlink() and not getattr(place, "is_junction", lambda: False)():
                shutil.rmtree(place, ignore_errors=True)
                deleted += not place.exists()
            if note is not None and not os.path.lexists(place):
                _forget(note)
    return deleted
