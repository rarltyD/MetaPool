"""How much an analysis can still write without filling its disk.

Inside WSL the Linux file system lives in one file on a Windows drive (ext4.vhdx).
Linux reports the free space of that virtual disk — 1 TB by default — and that can be
far more than the Windows drive under it still has: the file grows whenever Linux writes
to a block it never used before, and it does not shrink when Linux deletes. When the
drive is full the file cannot grow, the writes fail with I/O errors and the kernel turns
the file system read-only, while it still says that there is room.

So what can certainly be written is the smaller of the two: Linux's own free space, and
the free space of the Windows drive that holds the disk file, read live through its
/mnt/<letter> mount. Space freed inside Linux is not added: ext4 may put new data on
blocks the file never had, and only compacting the file gives that space back to the
drive (docs/read_only_disk.md).

The guard looks at that every half second while an analysis runs and stops it below
FLOOR — still with room to record the stop, and resumable once space is freed — instead
of letting the disk run full under it.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import zlib
from typing import Callable

GIB = 1024 ** 3
# An analysis stops below this, and one is not started below it: room for the job's own
# records, for Windows, and for what is written between two looks of the guard.
FLOOR = 4 * GIB
GUARD_SECONDS = 0.5
# how a disk is named where two folders are compared: a Windows drive, or a file system of this Linux
DRIVE_NAME = r"[A-Z]:|fs[0-9]+"
LXSS = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Lxss"
# the code pages of Windows consoles by language (only the Russian ones were read, so a folder named in
# Chinese or German was not found): Cyrillic, Western, Central European, Turkish, Chinese, Japanese, Korean, Greek,
# Baltic, Hebrew, Arabic, Thai, Vietnamese
CODE_PAGES = ("utf-8", "cp866", "cp1251", "cp850", "cp437", "cp1252", "cp852", "cp1250", "cp857", "cp1254", "gbk",
              "cp950", "cp932", "cp949", "cp737", "cp1253", "cp775", "cp1257", "cp862", "cp1255", "cp720", "cp1256",
              "cp874", "cp1258")

# window messages (gui/i18n.py RUNTIME): what a refusal or a stop says
LOW_SPACE_MESSAGE = ("The disk is nearly full: only {free} GiB can still be written{where}. MetaPool stops below "
                     "{floor} GiB so that its Linux disk cannot fill up and turn read-only; nothing done so far is "
                     "lost. Free space, then start or resume the analysis.")
WINDOWS_DRIVE_TEXT = (" on drive {drive}, which holds MetaPool's Linux disk; space freed inside Linux reaches that "
                      "drive only after the disk is compacted (docs/read_only_disk.md)")
UNKNOWN_DRIVE_MESSAGE = ("The Windows drive that holds MetaPool's Linux disk was not found, so only the Linux disk's "
                         "own free space is watched; keep that drive from filling up.")


@dataclass(frozen=True)
class Room:
    """What can be written at a path: `free` = min(`linux`, `windows`) when the path lies
    on WSL's own disk and its Windows drive is known, else `linux`."""
    free: int
    linux: int
    windows: int | None = None
    drive: str | None = None      # e.g. "G:" — the drive of ext4.vhdx; outside WSL the file system, volume_of()

    @property
    def windows_limits(self) -> bool:
        return self.windows is not None and self.windows < self.linux

    def where(self) -> str:
        """Names the Windows drive when it, and not Linux, is what limits."""
        return WINDOWS_DRIVE_TEXT.format(drive=self.drive or "?") if self.windows_limits else ""


def gib(value: int | float) -> str:
    return f"{max(value, 0) / GIB:.1f}"


def low_space_message(room: Room, floor: int = FLOOR) -> str:
    return LOW_SPACE_MESSAGE.format(free=gib(room.free), where=room.where(), floor=gib(floor))


def in_wsl() -> bool:
    try:
        return "microsoft" in Path("/proc/version").read_text(encoding="ascii", errors="replace").lower()
    except OSError:
        return False


_lock = threading.Lock()
_found: list = []          # [Path | None] once looked up in this process


def linux_disk_file() -> Path | None:
    """This WSL system's ext4.vhdx as seen from Linux (/mnt/<letter>/...), or None: not
    WSL, Windows programs cannot be started from here, or the entry is not found.
    METAPOOL_LINUX_DISK names the file directly. Looked up once per process."""
    with _lock:
        if not _found:
            _found.append(_find_disk_file())
        return _found[0]


def windows_drive_unknown() -> bool:
    """In WSL, but the disk file (and so its drive's free space) could not be found."""
    return in_wsl() and linux_disk_file() is None


def _find_disk_file() -> Path | None:
    given = os.environ.get("METAPOOL_LINUX_DISK", "").strip()
    if given:
        return Path(given) if Path(given).is_file() else None
    name = os.environ.get("WSL_DISTRO_NAME")
    if not name or not in_wsl():
        return None
    for reg in ("reg.exe", "/mnt/c/Windows/System32/reg.exe"):
        try:
            raw = subprocess.run([reg, "query", LXSS, "/s"], capture_output=True, timeout=30, cwd="/",
                                 stdin=subprocess.DEVNULL).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        # reg.exe writes in the console's code page: a folder name that is not ASCII
        # reads right in only one of them, and only that one names an existing file.
        tried = set()
        for encoding in CODE_PAGES:
            try:
                entry = _registered(raw.decode(encoding), name)
            except UnicodeDecodeError:
                continue
            if entry[0] is None:
                break                    # reg.exe answered: this system has no entry
            if entry not in tried:
                tried.add(entry)
                disk = _from_windows(*entry)
                if disk is not None:
                    return disk
        return None
    return None


def _registered(text: str, name: str) -> tuple[str | None, str]:
    """BasePath and VhdFileName of the system `name` in `reg query ... /s` output."""
    for block in text.split("HKEY_CURRENT_USER")[1:]:
        values = {}
        for line in block.splitlines():
            fields = line.strip().split(None, 2)
            if len(fields) == 3 and fields[1] == "REG_SZ":
                values[fields[0]] = fields[2].strip()
        if values.get("DistributionName") == name and values.get("BasePath"):
            return values["BasePath"].removeprefix("\\\\?\\"), values.get("VhdFileName", "ext4.vhdx")
    return None, "ext4.vhdx"


def _from_windows(base: str, file_name: str) -> Path | None:
    try:
        folder = subprocess.run(["wslpath", "-a", base], capture_output=True, text=True, timeout=30, check=True,
                                cwd="/", stdin=subprocess.DEVNULL).stdout.strip()
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        return None
    disk = Path(folder) / file_name
    return disk if folder and disk.is_file() else None


def _drive(disk: Path) -> str:
    return drive_of(disk) or str(disk.parent)


def drive_of(path) -> str | None:
    """The Windows drive ("G:") of a /mnt/<letter>/... path as WSL mounts it, else None."""
    parts = Path(path).parts       # ("/" or, in the Windows unit tests, "\\", "mnt", "g", ...)
    if len(parts) > 2 and parts[0] in ("/", "\\") and parts[1] == "mnt" and len(parts[2]) == 1 and parts[2].isalpha():
        return parts[2].upper() + ":"
    return None


def volume_of(path) -> str | None:
    """The disk a folder is on, to compare with Room.drive: drive_of() for a Windows drive; for a folder of
    the Linux disk itself the drive that holds that disk; outside WSL its file system."""
    drive = drive_of(path)
    if not sys.platform.startswith("linux") or drive is not None and in_wsl():
        return drive            # outside WSL /mnt/d is an ordinary folder
    probe = _existing(path)
    if not in_wsl():
        return _file_system(probe)
    disk = linux_disk_file()
    return _drive(disk) if disk is not None and _on_linux_disk(probe) else None


def _file_system(probe: Path, mounts: str | None = None) -> str:
    """The file system's own name, "fs<number>". The subvolumes of one Btrfs disk and the datasets of one ZFS
    pool have device numbers of their own but share their free space: they are one disk here."""
    try:
        text = Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="replace") if mounts is None else mounts
        real = str(probe.resolve() if mounts is None else probe)
        best, source = "", None
        for line in text.splitlines():
            before, _, after = line.partition(" - ")
            point = re.sub(r"\\([0-7]{3})", lambda code: chr(int(code[1], 8)), before.split()[4])
            if len(point) >= len(best) and (real + "/").startswith(point.rstrip("/") + "/"):
                best, source = point, after.split()[:2]
        if source and source[0] in ("btrfs", "zfs"):
            return f"fs{zlib.crc32((source[1] if source[0] == 'btrfs' else source[1].split('/')[0]).encode())}"
    except (OSError, IndexError):
        pass
    return f"fs{os.stat(probe).st_dev}"


def shown_drive(drive: str | None, path) -> str:
    """A disk's name for the user: a Windows drive as it is, a file system by the folder it is mounted on."""
    if drive is None or not drive.startswith("fs"):
        return drive or "?"
    probe = _existing(path)
    while probe != probe.parent and not os.path.ismount(probe):
        probe = probe.parent
    return str(probe)


def _own_room(probe: Path, free: int) -> Room:
    """A folder whose file system is no file on a Windows drive: its own free space is all there is.
    Outside WSL the copies of the results kept on the same disk are counted against it (volume_of)."""
    if not sys.platform.startswith("linux") or in_wsl():
        return Room(free, free)
    return Room(free, free, free, volume_of(probe))


def _existing(path) -> Path:
    probe = Path(path)
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return probe


def _on_linux_disk(path: Path) -> bool:
    """On the file system of WSL's own disk (the root's), not on /mnt/<letter>."""
    try:
        return os.stat(path).st_dev == os.stat("/").st_dev
    except OSError:
        return False


def room(path, *, disk_file: Callable[[], Path | None] = linux_disk_file) -> Room:
    """What can certainly be written at `path` (or its nearest existing folder)."""
    probe = _existing(path)
    linux = shutil.disk_usage(probe).free
    disk = disk_file()
    if disk is None or not _on_linux_disk(probe):
        return _own_room(probe, linux)
    try:
        windows = shutil.disk_usage(disk.parent).free
    except OSError:
        return Room(linux, linux)
    return Room(min(linux, windows), linux, windows, _drive(disk))


def planning_room(path, *, disk_file: Callable[[], Path | None] = linux_disk_file) -> Room:
    """What a job can plan to write at `path`: as room(), but the blocks that the
    Linux disk's file already holds and Linux no longer uses count as well — writing them
    again does not grow the file (measured: 1 GiB written again after it was
    deleted grew ext4.vhdx by 0 bytes). Greedy by levels needs this to size its groups:
    each group deletes its passes before the next one writes them again, and counted
    strictly the drive would seem to fill group by group. `windows` is then the drive's
    free space plus those blocks. The guard and the checks before each stage keep to
    room(), so a group that does not find its blocks again is still stopped in time."""
    probe = _existing(path)
    usage = shutil.disk_usage(probe)
    disk = disk_file()
    if disk is None or not _on_linux_disk(probe):
        return _own_room(probe, usage.free)
    try:
        windows = shutil.disk_usage(disk.parent).free
        info = disk.stat()
    except OSError:
        return Room(usage.free, usage.free)
    held = info.st_size
    if getattr(info, "st_blocks", 0):
        held = min(held, info.st_blocks * 512)      # a sparse file holds less than its length
    writable = windows + max(0, held - usage.used)
    return Room(min(usage.free, writable), usage.free, writable, _drive(disk))


class DiskGuard:
    """Stops a running analysis before its disk fills.

    Every `every` seconds it asks what can be written at each path; the first time the
    least of them is below `floor` it remembers that Room in `low` and calls `stop` —
    the controller's own cancel, so the engines stop as they do for the Stop button,
    and the job is kept for a resume."""

    def __init__(self, paths, stop: Callable[[], None], *, floor: int = FLOOR, every: float = GUARD_SECONDS,
                 measure: Callable[[Path], Room] = room):
        self.paths = [Path(path) for path in paths]
        self.stop, self.floor, self.every, self.measure = stop, floor, every, measure
        self.low: Room | None = None
        self._done = threading.Event()
        # close() and the decision to stop take it in turn: once close() has returned, the
        # guard stops nothing (a measurement that stalled past the job's
        # end could stop the next job of the same controller)
        self._lock = threading.RLock()
        self._thread = threading.Thread(target=self._watch, name="metapool-disk-guard", daemon=True)

    def start(self) -> "DiskGuard":
        self._thread.start()
        return self

    def close(self) -> None:
        with self._lock:
            self._done.set()
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)

    def _watch(self) -> None:
        while not self._done.wait(self.every):
            measured = []
            for path in self.paths:
                try:
                    measured.append(self.measure(path))
                except (OSError, ValueError):
                    continue             # a folder in the middle of being replaced
            if not measured:
                continue
            # Each path on its own: one that cannot be measured must not hide a disk that is full.
            least = min(measured, key=lambda found: found.free)
            if least.free < self.floor:
                with self._lock:
                    if self._done.is_set():
                        return           # closed while it measured: the job it watched is over
                    self.low = least
                    try:
                        self.stop()
                    except Exception:
                        pass             # what the stopped job raises is what gets reported
                return
