"""Published workspace artifacts must retain the workspace's access permissions.

Python's Windows mkdtemp uses a private 0700 ACL. Renaming that directory
would hide generated packages from a different desktop user/worker identity.
Create unpredictable staging names with the normal inherited parent ACL.
"""

from pathlib import Path
import ctypes
import errno
import os
import sys
import time
import uuid


RETRY_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.8, 1.6, 3.2)


def with_lock_retry(operation, *, check_cancelled=None):
    """operation(), retried while OneDrive or a scanner briefly holds a Windows
    file (WinError 5/32/33). Elsewhere, and once the delays are used, it raises."""
    for attempt in range(len(RETRY_DELAYS) + 1):
        if check_cancelled is not None:
            check_cancelled()
        try:
            return operation()
        except PermissionError as error:
            if os.name != "nt" or getattr(error, "winerror", None) not in {5, 32, 33} or attempt == len(RETRY_DELAYS):
                raise
            time.sleep(RETRY_DELAYS[attempt])


def replace_with_retry(source: str | Path, destination: str | Path) -> None:
    """os.replace with the Windows lock retry (a finished file is never lost to it)."""
    with_lock_retry(lambda: os.replace(source, destination))


def folder_id(folder: Path) -> int | None:
    """What tells this folder from another one that gets its name later; None when there is none."""
    try:
        return folder.stat().st_ino
    except FileNotFoundError:
        return None


def file_marks(path: Path) -> set:
    """What a file is known by whatever it is called: two names of one file (links, hard ones too) have a mark in common. Where the
    file system gives no number of its own (0) there is only the path."""
    about = path.stat()
    return {path.resolve()} | ({(about.st_dev, about.st_ino)} if about.st_ino else set())


def set_aside(folder: Path, seen: int | None) -> bool:
    """A damaged folder of a cache shared by jobs gives up its name, for a new one to be made. `seen`: its folder_id before it was
    read. False when another job, which found the same, has published a new one meanwhile: that one stays, and is to be looked at."""
    now = folder_id(folder)
    if now is None:
        return True     # another job has set it aside, and makes a new one too
    if now != seen:
        return False
    try:
        folder.rename(folder.with_name(f"{folder.name}.set-aside-{uuid.uuid4().hex[:8]}"))
    except FileNotFoundError:
        pass            # ... at this very moment
    return True


def staging_directory(parent: str | Path, prefix: str) -> Path:
    root = Path(parent).resolve()
    root.mkdir(parents=True, exist_ok=True)
    if any(char in prefix for char in "/\\") or prefix in {".", ".."}:
        raise ValueError("Invalid staging directory prefix")
    for _ in range(10):
        target = root / (prefix + uuid.uuid4().hex)
        try:
            target.mkdir(mode=0o777)
            return target
        except FileExistsError:
            continue
    raise FileExistsError("Cannot allocate a new staging directory")


def _linux_rename_new(source: Path, destination: Path) -> None:
    """Atomically refuse every existing destination, including an empty directory."""
    library = ctypes.CDLL(None, use_errno=True)
    try:
        rename = library.renameat2
    except AttributeError as error:
        raise RuntimeError("Linux renameat2 is required for immutable publication") from error
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    # AT_FDCWD=-100, RENAME_NOREPLACE=1. An unsupported filesystem (including
    # some mounted Windows filesystems) must fail, never fall back to rename.
    if rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(destination))


def rename_new(source: str | Path, destination: str | Path) -> None:
    """A finished folder gets its name in one step; FileExistsError when something has that name already. Windows' rename refuses
    whatever is there. Linux's takes the place of an empty folder without a word, and says of a full one only that it is not empty:
    it is asked not to replace. Where the filesystem does not know that (the drives of Windows seen from WSL), the name is looked
    at just before."""
    if os.name != "nt":
        try:
            return _linux_rename_new(Path(source), Path(destination))
        except (OSError, RuntimeError) as error:
            if isinstance(error, OSError) and error.errno not in (errno.EINVAL, errno.ENOSYS, errno.ENOTSUP):
                raise
        if os.path.lexists(destination):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(destination))
    try:
        os.rename(source, destination)
    except OSError as error:
        if error.errno == errno.ENOTEMPTY:      # made in this very instant
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(destination)) from error
        raise


def publish_directory(source: str | Path, destination: str | Path, *, check_cancelled=None) -> None:
    """Rename a completed sibling staging directory, allowing brief Windows locks.

    A persistent access refusal still fails. No ACL, policy or artifact changes
    are made. Linux uses atomic RENAME_NOREPLACE; Windows rename already
    refuses an existing directory. Filesystems lacking this guarantee fail.
    """
    source, destination = Path(source), Path(destination)
    if source.is_symlink():
        raise ValueError("Publication source must not be a symlink")
    if source.absolute().parent.resolve() != destination.absolute().parent.resolve():
        raise ValueError("Publication requires sibling directories")
    def attempt():
        if destination.exists() or destination.is_symlink():
            raise FileExistsError("Publication destination already exists")
        if sys.platform == "linux" and os.name != "nt":
            _linux_rename_new(source, destination)
        else:
            source.rename(destination)
    with_lock_retry(attempt, check_cancelled=check_cancelled)
