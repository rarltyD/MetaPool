"""Give the space freed inside Linux back to the Windows drive that holds MetaPool's Linux disk.

The Linux disk is one file (ext4.vhdx). It grows whenever Linux writes to a block it never used and it never
shrinks by itself (platform/disk.py), so deleting old analyses inside Linux leaves the Windows drive as
full as it was. What gives the space back is Windows' compaction of the file while nothing uses it. The
window («Debug…», «Compact the Linux disk…») does it:

1. one compaction at a time (a lock in this user's temporary folder); the caller closes its worker;
   `wsl --shutdown` stops every WSL system, and nothing goes on until this process can open the file alone:
   while anything still holds it, nothing is compacted (compacting a disk in use is the common way to damage
   it);
2. this process asks Windows for the compaction itself (virtdisk.dll): as this user, without administrator
   rights and without attaching the disk, and it hears Windows' own reason when it is refused (of diskpart there
   is only an exit code). When something has started WSL again just before, WSL is stopped again, ATTEMPTS times at most;
3. only when Windows refuses this user, diskpart is asked as administrator. Two diskpart
   scripts and a batch file are written in a new folder of the window's work folder, one folder per compaction
   (another window never writes over them). diskpart reads a script in the console's code page, so the
   disk's path goes into it in Latin letters only: as it is, else its short (8.3) name, else through a junction
   with a Latin name in the folder MetaPool of %ProgramData% that points to the disk's folder and is removed
   afterwards. The batch runs with administrator rights — Windows asks the user — and the window waits for it.
   cmd.exe, diskpart and ping are named by their full paths in Windows' own System32, and cmd.exe runs in
   System32 without AutoRun commands (/d): no program of the same name in the work folder runs as administrator.
   The first script attaches the file read-only, compacts it and detaches it. If it fails — diskpart
   stops a script at its first error, maybe with the disk still attached — the second script detaches it
   after the 15 seconds Microsoft asks for between two diskpart scripts, and then the file must be
   free again: if Windows still holds it, the window says so (Disk Management detaches it, or a restart);
4. the file's size and the drive's free space before and after are reported, and one line about every attempt, a
   failed one too, is kept in `compact.log` in the window's work folder (scripts/collect_logs.ps1 takes it).

The contents of the disk do not change: Windows only gives back the blocks Linux no longer uses.

On purpose: the scripts lie in this user's own folder while Windows asks for the
rights, so a program running as this user could change them meanwhile. Such a program could as well change
MetaPool itself, which runs as this user and is what asks for the rights, so another folder would protect
nothing more."""
from __future__ import annotations

from contextlib import ExitStack
import ctypes
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import uuid

LXSS = r"Software\Microsoft\Windows\CurrentVersion\Lxss"
ERROR_SHARING_VIOLATION = 32
ERROR_LOCK_VIOLATION = 33
ERROR_CANCELLED = 1223
ERROR_MOD_NOT_FOUND = 126
VIRTUAL_DISK_ACCESS_METAOPS = 0x00200000
ATTEMPTS = 3            # how many times WSL is stopped when something starts it again before the compaction
WAIT_FOR_RELEASE_SECONDS = 120
WAIT_FOR_DETACH_SECONDS = 60
LOCK_NAME = "MetaPool-compact.lock"
LOG_NAME = "compact.log"

NOT_FOUND = "The file of the Linux disk of {name} is not registered in Windows; nothing was compacted"
STILL_HELD = ("Windows still holds MetaPool's Linux disk after «wsl --shutdown»: a WSL window, Docker or another "
              "program that uses WSL is open. Close it and compact again; nothing was compacted.")
REFUSED = "Administrator rights were not given, so the Linux disk was not compacted"
NOT_STARTED = "Windows could not start diskpart as administrator (error {code}); nothing was compacted"
FAILED = "diskpart could not compact the Linux disk (exit code {code}); the disk is as it was. diskpart said: {said}"
CANNOT_OPEN = "Cannot open the Linux disk {disk} (Windows error {error}); nothing was compacted"
NOT_ASCII = ("The path of the Linux disk has characters diskpart cannot read from a script, and no Latin name for it "
             "could be made: {path}. Compact it by hand as docs/read_only_disk.md says; nothing was compacted.")
STILL_ATTACHED = ("diskpart could not compact the Linux disk (exit code {code}), and Windows still holds its file: it "
                  "may still be attached. Detach it in Disk Management (Action, Detach VHD) or restart Windows before "
                  "MetaPool connects to Linux again. diskpart said: {said}")
BUSY = "Another MetaPool window is compacting the Linux disk now; wait until it ends"
NO_SYSTEM = "Windows' System32 folder was not found; nothing was compacted"

BATCH = ("@echo off\r\n"
         "rem MetaPool: written by the window to compact its Linux disk once, as administrator.\r\n"
         "rem Every program by its full path in System32: none of the same name in this folder runs.\r\n"
         "\"{diskpart}\" /s \"%~dp0compact.txt\" > \"%~dp0diskpart.log\" 2>&1\r\n"
         "set code=%errorlevel%\r\n"
         "rem diskpart stops a script at its first error, maybe with the disk attached: it is detached after\r\n"
         "rem the 15 seconds Microsoft asks for between two diskpart scripts.\r\n"
         "if not \"%code%\"==\"0\" \"{ping}\" -n 17 127.0.0.1 > nul\r\n"
         "if not \"%code%\"==\"0\" \"{diskpart}\" /s \"%~dp0detach.txt\" >> \"%~dp0diskpart.log\" 2>&1\r\n"
         "exit /b %code%\r\n")


class CompactError(RuntimeError):
    pass


class WindowsRefused(Exception):
    """Windows did not compact the file itself: its error and its own words for it, in the user's language."""

    def __init__(self, code: int):
        self.code = code
        try:
            words = " ".join(ctypes.FormatError(ctypes.c_int32(code).value).split())
        except (AttributeError, ValueError):
            words = "?"
        super().__init__(f"{words} (Windows error {code if code < 65536 else hex(code)})")


def registered_disk(distribution: str, *, entries=None) -> Path | None:
    """The disk file of `distribution` as Windows registers it (HKCU …\\Lxss: BasePath, VhdFileName); None when
    it is not registered or the file is not there."""
    for values in (_registry_entries() if entries is None else entries):
        if values.get("DistributionName") == distribution and values.get("BasePath"):
            base = str(values["BasePath"]).removeprefix("\\\\?\\")
            disk = Path(base) / str(values.get("VhdFileName") or "ext4.vhdx")
            return disk if disk.is_file() else None
    return None


def _registry_entries() -> list[dict]:
    import winreg
    found = []
    try:
        root = winreg.OpenKey(winreg.HKEY_CURRENT_USER, LXSS)
    except OSError:
        return found
    with root:
        index = 0
        while True:
            try:
                name = winreg.EnumKey(root, index)
            except OSError:
                break
            index += 1
            try:
                with winreg.OpenKey(root, name) as key:
                    values = {}
                    for value_name in ("DistributionName", "BasePath", "VhdFileName"):
                        try:
                            values[value_name] = winreg.QueryValueEx(key, value_name)[0]
                        except FileNotFoundError:       # not every system has every one of them
                            pass
                    found.append(values)
            except OSError:
                continue        # one that cannot be read whole names no disk: its file could be another one's
    return found


def state(disk: Path) -> dict:
    """The disk file's size and the free space of its drive."""
    return {"disk_bytes": disk.stat().st_size, "drive_free": shutil.disk_usage(disk.anchor or disk.parent).free,
            "drive": disk.drive or None}


def in_use(disk: Path) -> bool:
    """True while another process holds the file: WSL keeps it open while any of its systems runs, and Windows
    while the file is attached."""
    if os.name != "nt":
        return False
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel32.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                       wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    # read access, shared with nobody: refused while anyone else has the file open
    handle = create(str(disk), 0x80000000, 0, None, 3, 0x80, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        error = ctypes.get_last_error()
        if error in (ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION):
            return True
        raise CompactError(CANNOT_OPEN.format(disk=disk, error=error))
    kernel32.CloseHandle(handle)
    return False


def compact_file(disk: Path) -> None:
    """Asks Windows to compact a virtual disk's file that nobody has open (CompactVirtualDisk), and waits for it.
    Any user who may write the file may ask, and the disk is not attached. Windows says nothing of its progress
    (its figures for it stay the same until the end). Raises WindowsRefused: nothing inside the disk has changed
    then either."""
    from ctypes import wintypes

    class StorageType(ctypes.Structure):        # all zero: Windows knows the kind of the disk by its file's name
        _fields_ = [("DeviceId", wintypes.ULONG), ("VendorId", ctypes.c_ubyte * 16)]

    class Parameters(ctypes.Structure):
        _fields_ = [("Version", wintypes.DWORD), ("Reserved", wintypes.ULONG)]

    try:
        virtdisk = ctypes.WinDLL("virtdisk.dll")
        open_disk, compact_disk = virtdisk.OpenVirtualDisk, virtdisk.CompactVirtualDisk
    except (AttributeError, OSError) as error:
        raise WindowsRefused(getattr(error, "winerror", None) or ERROR_MOD_NOT_FOUND) from error
    open_disk.argtypes = [ctypes.POINTER(StorageType), wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                          ctypes.c_void_p, ctypes.POINTER(wintypes.HANDLE)]
    compact_disk.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(Parameters), ctypes.c_void_p]
    open_disk.restype = compact_disk.restype = wintypes.DWORD
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = wintypes.HANDLE()
    code = open_disk(ctypes.byref(StorageType()), str(disk), VIRTUAL_DISK_ACCESS_METAOPS, 0, None, ctypes.byref(handle))
    if code:
        raise WindowsRefused(code)
    try:
        code = compact_disk(handle, 0, ctypes.byref(Parameters(1, 0)), None)        # returns when it is done
    finally:
        kernel32.CloseHandle(handle)
    if code:
        raise WindowsRefused(code)


def shutdown_wsl(wsl: str | None = None) -> None:
    executable = wsl or shutil.which("wsl.exe") or "wsl.exe"
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    subprocess.run([executable, "--shutdown"], capture_output=True, timeout=180, stdin=subprocess.DEVNULL, **options)


def system_folder() -> str:
    """Windows' own System32, as Windows names it (never found through PATH or the current folder)."""
    if os.name != "nt":
        return r"C:\Windows\System32"
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    function = kernel32.GetSystemDirectoryW
    function.argtypes = [wintypes.LPWSTR, wintypes.UINT]
    function.restype = wintypes.UINT
    buffer = ctypes.create_unicode_buffer(520)
    size = function(buffer, 520)
    if not size or size >= 520:
        raise CompactError(NO_SYSTEM)
    return buffer.value


def _safe(text: str) -> bool:
    """A path diskpart reads from a script as written: printable ASCII, no quote."""
    return bool(text) and all(" " <= character <= "~" for character in text) and '"' not in text


def batch(system: str) -> str:
    """The batch that runs the two scripts, with diskpart and ping by their full paths in `system`."""
    if not _safe(system) or any(character in system for character in "%^&|<>()!"):
        raise CompactError(NO_SYSTEM)
    return BATCH.format(diskpart=system + "\\diskpart.exe", ping=system + "\\PING.EXE")


def short_path(path: str) -> str | None:
    """The 8.3 name Windows keeps for `path`, if the volume keeps such names."""
    if os.name != "nt":
        return None
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    function = kernel32.GetShortPathNameW
    function.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    function.restype = wintypes.DWORD
    size = function(path, None, 0)
    if not size:
        return None
    buffer = ctypes.create_unicode_buffer(size)
    return buffer.value if function(path, buffer, size) else None


def make_junction(target: str, link: str) -> None:
    import _winapi
    _winapi.CreateJunction(target, link)


def script_path(disk: Path, *, short=short_path, junction=make_junction, links_root=None) -> tuple[str, Path | None]:
    """The disk's path as a diskpart script can name it, and the junction made for that (None: none)."""
    text = str(disk)
    if _safe(text):
        return text, None
    shortened = short(text)
    if shortened and _safe(shortened):
        return shortened, None
    root = Path(links_root) if links_root else Path(os.environ.get("ProgramData") or r"C:\ProgramData") / "MetaPool"
    link = root / f"compact-{uuid.uuid4().hex[:12]}"
    if not (_safe(disk.name) and _safe(str(link))):
        raise CompactError(NOT_ASCII.format(path=text))
    try:
        root.mkdir(parents=True, exist_ok=True)
        junction(str(disk.parent), str(link))
    except OSError as error:
        raise CompactError(NOT_ASCII.format(path=text)) from error
    return str(link / disk.name), link


def scripts(path: str) -> tuple[str, str]:
    """The two diskpart scripts for the disk at `path`: compact (attach read-only, compact, detach) and
    detach alone."""
    if not _safe(path):
        raise CompactError(NOT_ASCII.format(path=path))
    select = f'select vdisk file="{path}"\r\n'
    return (select + "attach vdisk readonly\r\ncompact vdisk\r\ndetach vdisk\r\nexit\r\n",
            select + "detach vdisk\r\nexit\r\n")


def run_elevated(batch_file: Path, system: str | None = None) -> int:
    """Runs `batch_file` with administrator rights (Windows asks the user) through System32's cmd.exe, without
    its AutoRun commands and in System32; waits for it and gives its exit code."""
    from ctypes import wintypes

    class ShellExecuteInfo(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG), ("hwnd", wintypes.HWND),
                    ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
                    ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
                    ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
                    ("dwHotKey", wintypes.DWORD), ("hIconOrMonitor", wintypes.HANDLE), ("hProcess", wintypes.HANDLE)]

    system = system or system_folder()
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(ShellExecuteInfo)]
    shell32.ShellExecuteExW.restype = wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    info = ShellExecuteInfo()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = 0x00000040              # SEE_MASK_NOCLOSEPROCESS: the process handle, to wait for it
    info.lpVerb = "runas"
    info.lpFile = os.path.join(system, "cmd.exe")
    info.lpParameters = f'/d /s /c ""{batch_file}""'    # /s: the outer quotes go, the path keeps its own
    info.lpDirectory = system
    info.nShow = 0                       # SW_HIDE: no console window
    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        error = ctypes.get_last_error()
        raise CompactError(REFUSED if error == ERROR_CANCELLED else NOT_STARTED.format(code=error))
    if not info.hProcess:
        raise CompactError(NOT_STARTED.format(code="no process"))
    try:
        if kernel32.WaitForSingleObject(info.hProcess, 0xFFFFFFFF) != 0:     # INFINITE; WAIT_OBJECT_0
            raise CompactError(NOT_STARTED.format(code=ctypes.get_last_error()))
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code)):
            raise CompactError(NOT_STARTED.format(code=ctypes.get_last_error()))
        return int(code.value)
    finally:
        kernel32.CloseHandle(info.hProcess)


def _read_log(path: Path) -> str:
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    encoding = "utf-8"
    if os.name == "nt":
        try:
            encoding = f"cp{ctypes.windll.kernel32.GetOEMCP()}"      # diskpart writes in the console's code page
            "".encode(encoding)
        except (AttributeError, LookupError, OSError):
            encoding = "utf-8"
    return raw.decode(encoding, errors="replace")


def _tail(text: str, size: int = 600) -> str:
    text = " ".join(line.strip() for line in text.splitlines() if line.strip())
    return text if len(text) <= size else "…" + text[-size:]


def compact(disk: Path, *, workdir: Path, wsl: str | None = None, shutdown=shutdown_wsl, held=in_use, itself=compact_file,
            elevate=run_elevated, short=short_path, junction=make_junction, links_root=None,
            wait_seconds: float = WAIT_FOR_RELEASE_SECONDS, detach_seconds: float = WAIT_FOR_DETACH_SECONDS,
            sleep=time.sleep, clock=time.monotonic, system: str | None = None, lock: Path | None = None) -> dict:
    """Compacts MetaPool's Linux disk `disk` (see the module's description). The caller has closed its own
    worker; every WSL system is stopped here. Raises CompactError, and compacts nothing, when another window is
    compacting, when the file stays held, or when Windows refuses this user and diskpart cannot do it either."""
    from metapool.runtime.store import JobError, exclusive_file
    disk, workdir = Path(disk), Path(workdir)
    guard = ExitStack()
    try:
        guard.enter_context(exclusive_file(Path(lock) if lock is not None else Path(tempfile.gettempdir()) / LOCK_NAME))
    except JobError as error:
        raise CompactError(BUSY) from error
    with guard:
        line = {"at": datetime.now().astimezone().isoformat(timespec="seconds"), "disk": str(disk)}
        try:
            line["before"], started = state(disk), clock()
            for attempt in range(1, ATTEMPTS + 1):
                line["attempts"] = attempt
                shutdown(wsl)
                if not _wait_free(disk, held, wait_seconds, sleep, clock):
                    raise CompactError(STILL_HELD)
                try:
                    itself(disk)
                    line["by"] = "windows"
                    break
                except WindowsRefused as error:
                    line["refused"], refused = str(error), error
                if refused.code not in (ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION):
                    line["by"] = "diskpart"
                    line["said"] = _with_diskpart(disk, workdir, refused, held=held, elevate=elevate, short=short,
                                                  junction=junction, links_root=links_root, sleep=sleep, clock=clock,
                                                  detach_seconds=detach_seconds, system=system)
                    break
            else:                                       # each time something had started WSL again
                raise CompactError(STILL_HELD) from refused
            line["after"], line["seconds"] = state(disk), round(clock() - started)
            return line
        except Exception as error:
            line["error"] = str(error) or type(error).__name__
            raise
        finally:
            _keep(workdir / LOG_NAME, line)


def _keep(log: Path, line: dict) -> None:
    """One line about an attempt; a log that cannot be written stops nothing."""
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(line, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _wait_free(disk: Path, held, seconds: float, sleep, clock) -> bool:
    deadline = clock() + seconds
    while held(disk):
        if clock() > deadline:
            return False
        sleep(1)
    return True


def _with_diskpart(disk: Path, workdir: Path, refused: WindowsRefused, *, held, elevate, short, junction, links_root,
                   detach_seconds, sleep, clock, system) -> str:
    """The same by diskpart as administrator, after Windows `refused` this user; gives what diskpart said."""
    command = batch(system or system_folder())
    named, link = script_path(disk, short=short, junction=junction, links_root=links_root)
    folder = None
    try:
        compact_text, detach_text = scripts(named)
        folder = workdir / uuid.uuid4().hex[:12]        # this compaction's own folder
        folder.mkdir(parents=True)
        for name, text in (("compact.txt", compact_text), ("detach.txt", detach_text), ("compact.cmd", command)):
            with open(folder / name, "x", encoding="ascii", newline="") as stream:
                stream.write(text)
        code = elevate(folder / "compact.cmd")
        said = _tail(_read_log(folder / "diskpart.log")) or "nothing"
        if code != 0:
            words = f"{said} | Windows: {refused}"
            # the second script has detached the disk, or tried to: the file must be free again
            free = _wait_free(disk, held, detach_seconds, sleep, clock)
            raise CompactError((FAILED if free else STILL_ATTACHED).format(code=code, said=words))
        return said
    finally:
        if link is not None:
            try:
                os.rmdir(link)              # the junction only; the disk's folder stays
            except OSError:
                pass
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)
