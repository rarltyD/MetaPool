"""The MetaPool Linux disk carried between PCs: helpers for
Install-MetaPool.cmd --attach / --detach (scripts/install_new_pc.py).

The disk is the WSL system's own ext4.vhdx (all runtimes, packages and
databases). Another PC registers it where it lies (`wsl --import-in-place`),
nothing is copied. The MetaPool runtime inside pins the WSL name it was
installed under (wsl_worker refuses another), so the disk keeps its name when
it is free; under another name a new runtime is installed (as --update).

Detaching only stops the system and checks that Windows released the file:
`wsl --unregister` of such a system DELETES the disk with every database, so
it is never run here and the guide warns against it.

Another PC with another Windows user: WSL leaves an ext4.vhdx to the user
who made it and to the Administrators group, so WSL of another user is refused
the file. --attach then offers to add that user to the file's access list: icacls
run as administrator (grant_command), one entry more; the first PC's user keeps
its access, and the owner and the data do not change.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path, PureWindowsPath
import re
import subprocess

LXSS = r"Software\Microsoft\Windows\CurrentVersion\Lxss"
VHDX = "ext4.vhdx"
SID = re.compile(r"S-1-\d+(-\d+)+")
GENERIC_READ, GENERIC_WRITE = 0x80000000, 0x40000000
SHARE_ALL = 0x7  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
ACCESS_DENIED, SHARING_VIOLATION, LOCK_VIOLATION, CANCELLED = 5, 32, 33, 1223


def windows_key(path) -> str:
    r"""A comparable form of a Windows path: no \\?\ prefix, no trailing slash, any case."""
    text = str(path)
    for prefix in ("\\\\?\\", "\\??\\"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    return str(PureWindowsPath(text)).rstrip("\\").casefold()


def registered_systems(read=None) -> dict[str, Path]:
    """WSL systems of this Windows user: name -> folder of its disk (BasePath).
    Read-only (HKCU ... Lxss); read() may supply [(name, base path)] in tests."""
    if read is None:
        def read():
            import winreg
            found = []
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, LXSS) as root:
                index = 0
                while True:
                    try:
                        guid = winreg.EnumKey(root, index)
                    except OSError:
                        break
                    index += 1
                    with winreg.OpenKey(root, guid) as key:
                        try:
                            found.append((winreg.QueryValueEx(key, "DistributionName")[0],
                                          winreg.QueryValueEx(key, "BasePath")[0]))
                        except OSError:
                            continue
            return found
    try:
        rows = read()
    except OSError:
        return {}
    return {name: Path(_folder(base)) for name, base in rows}


def _folder(base: str) -> str:
    r"""The folder a registration names. The \\?\ prefix is dropped before a drive path, as the tools here read it;
    before anything else (a volume's GUID, where a disk is mounted without a letter) it stays, because the rest
    alone is a relative path that exists nowhere - and a registration that looks gone while its disk is there is
    the one case in which --unregister would delete that disk."""
    rest = base[4:] if base.startswith("\\\\?\\") else base
    return rest if rest == base or re.fullmatch(r"[A-Za-z]:[\\/].*", rest, re.S) else base


def system_of_disk(vhdx: Path, systems: dict[str, Path]) -> str | None:
    """The registered system whose disk is this file, if any."""
    folder = windows_key(Path(vhdx).parent)
    for name, base in systems.items():
        if windows_key(base) == folder:
            return name
    return None


def find_disk(folder_root: Path, given: Path | None = None) -> Path:
    """The disk to attach: the given file (or folder holding ext4.vhdx), else the
    one MetaPool disk on the drive of this MetaPool folder (<drive>\\MetaPool\\wsl,
    directly or one folder deeper)."""
    if given is not None:
        path = Path(given)
        if path.is_dir():
            path = path / VHDX
        if path.name.casefold() != VHDX or not path.is_file():
            raise FileNotFoundError(f"No {VHDX} at {given}")
        return path.resolve()
    return _find_under(Path(Path(folder_root).resolve().anchor))


def _find_under(drive: Path) -> Path:
    base = drive / "MetaPool" / "wsl"
    found = [base / VHDX] if (base / VHDX).is_file() else []
    if not found and base.is_dir():
        found = sorted(child / VHDX for child in base.iterdir() if (child / VHDX).is_file())
    if len(found) != 1:
        where = "none" if not found else ", ".join(map(str, found))
        raise FileNotFoundError(f"Expected one MetaPool Linux disk under {base} (found: {where}); "
                                "give it with --attach <path to ext4.vhdx>")
    return found[0].resolve()


def config_from_manifest(manifest: dict, manifest_sha256: str, linux_root: str) -> dict:
    """The worker configuration of an installed runtime, rebuilt from its
    worker-manifest.json and that file's SHA-256 (what install_wsl_worker.py
    printed when it installed the runtime)."""
    from metapool.runtime.wsl_worker import canonical_hash  # the worker's own fingerprint
    identity = manifest["identity"]
    return {"schema_version": 1, "distribution": manifest["distribution"], "user": identity["username"],
            "identity": identity, "linux_root": linux_root,
            "python": manifest["python_runtime"]["python_launch_path"],
            "worker_module": "metapool.runtime.wsl_worker", "runtime_id": manifest["runtime_id"],
            "runtime_fingerprint": canonical_hash(manifest),
            "worker_manifest_sha256": manifest_sha256}


def same_source(manifest: dict, folder_root: Path) -> bool:
    """The runtime was installed from this MetaPool version: its src files are
    exactly this folder's (same names, same SHA-256)."""
    pinned = {name: digest for name, digest in manifest.get("files_sha256", {}).items() if name.startswith("src/")}
    root = Path(folder_root)
    here = {path.relative_to(root).as_posix(): path for path in (root / "src").rglob("*.py")
            if "__pycache__" not in path.parts}
    if not pinned or set(pinned) != set(here):
        return False
    return all(hashlib.sha256(here[name].read_bytes()).hexdigest() == digest for name, digest in pinned.items())


def _open_existing(path, access: int, share: int) -> tuple[bool, int]:
    """CreateFileW of an existing file (Windows only): (opened, Windows error code). The handle is closed at once."""
    if os.name != "nt":
        raise OSError("Only on Windows")
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    open_existing, attributes = 3, 0x80
    handle = kernel.CreateFileW(str(path), access, share, None, open_existing, attributes, None)
    if handle in (None, wintypes.HANDLE(-1).value):
        return False, ctypes.get_last_error()
    kernel.CloseHandle(handle)
    return True, 0


def released(vhdx: Path) -> bool:
    """Windows holds no handle to the disk: it opens with no sharing (Windows only)."""
    return _open_existing(vhdx, GENERIC_READ, 0)[0]


def can_open(vhdx: Path) -> bool | None:
    """Whether this Windows user may open the disk for reading and writing, as WSL must (Windows only).

    False: Windows refuses access, as to a disk made on another PC under another Windows user. None: the file
    is in use, so this PC's WSL holds it and can open it. A missing file raises FileNotFoundError."""
    opened, error = _open_existing(vhdx, GENERIC_READ | GENERIC_WRITE, SHARE_ALL)
    if opened:
        return True
    if error == ACCESS_DENIED:
        return False
    if error in (SHARING_VIOLATION, LOCK_VIOLATION):
        return None
    raise OSError(None, f"Windows error {error}", str(vhdx), error)


def _token_information(information: int):
    """One class of GetTokenInformation of this process's token (Windows only), as a ctypes buffer."""
    import ctypes
    from ctypes import wintypes
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    advapi.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
    advapi.GetTokenInformation.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                           ctypes.POINTER(wintypes.DWORD))
    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = wintypes.DWORD()
        advapi.GetTokenInformation(token, information, None, 0, ctypes.byref(size))  # its size first
        buffer = ctypes.create_string_buffer(max(size.value, 4))
        if not advapi.GetTokenInformation(token, information, buffer, len(buffer), ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        return buffer
    finally:
        kernel.CloseHandle(token)


def current_user() -> tuple[str, str]:
    """(DOMAIN\\name, SID) of the Windows user this process runs as (Windows only); the SID from the process
    token, so no program is looked up on PATH."""
    import ctypes
    from ctypes import wintypes
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = (ctypes.c_void_p,)
    advapi.ConvertSidToStringSidW.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR))
    buffer = _token_information(1)  # TokenUser: it begins with the pointer to the user's SID, inside the buffer
    text = wintypes.LPWSTR()
    if not advapi.ConvertSidToStringSidW(ctypes.c_void_p.from_buffer(buffer).value, ctypes.byref(text)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        sid = text.value
    finally:
        kernel.LocalFree(ctypes.cast(text, ctypes.c_void_p))
    return os.environ.get("USERDOMAIN", "") + "\\" + os.environ.get("USERNAME", ""), sid


def elevated_by_uac() -> bool:
    """This process was started «as administrator» (Windows only): its token is the full one of a user whose other
    programs, MetaPool's window among them, run without those rights (TokenElevationTypeFull). False with UAC off,
    when every program of an administrator has the same rights."""
    return int.from_bytes(_token_information(18).raw[:4], "little") == 2  # TokenElevationType


def security_descriptor(path) -> str:
    """The file's owner, group and access list as SDDL (Windows only); needs the right to read them."""
    import ctypes
    from ctypes import wintypes
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = (ctypes.c_void_p,)
    advapi.GetFileSecurityW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                        ctypes.POINTER(wintypes.DWORD))
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = (
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR), ctypes.c_void_p)
    parts = 0x1 | 0x2 | 0x4  # owner, group, access list
    needed = wintypes.DWORD()
    advapi.GetFileSecurityW(str(path), parts, None, 0, ctypes.byref(needed))
    if not needed.value:
        raise ctypes.WinError(ctypes.get_last_error())
    buffer = ctypes.create_string_buffer(needed.value)
    if not advapi.GetFileSecurityW(str(path), parts, buffer, needed, ctypes.byref(needed)):
        raise ctypes.WinError(ctypes.get_last_error())
    text = wintypes.LPWSTR()
    if not advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(buffer, 1, parts, ctypes.byref(text), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return text.value
    finally:
        kernel.LocalFree(ctypes.cast(text, ctypes.c_void_p))


def grant_command(vhdx: Path, sid: str) -> list[str]:
    """icacls with its full path (not looked up on PATH) giving one Windows user (its SID) full access to a WSL
    disk file: one entry more, the same full access WSL gives the user who made the disk; the other entries and
    the owner stay. --attach runs it as administrator: Windows' prompt then names icacls, published by
    Microsoft Windows, and nothing else runs with those rights."""
    path = Path(vhdx)
    if PureWindowsPath(str(path)).name.casefold() != VHDX:
        raise ValueError(f"Not a WSL disk file: {path}")
    if not SID.fullmatch(sid):
        raise ValueError(f"Not a Windows SID: {sid!r}")
    return [str(system_folder() / "icacls.exe"), str(path), "/grant", f"*{sid}:F"]


def system_folder() -> Path:
    """Windows' own System32 folder, from GetSystemDirectoryW rather than the environment, which the program that
    started the installer could have changed: what runs as administrator is Windows' icacls.
    Elsewhere (the unit tests on Linux) the usual C:\\Windows\\System32."""
    if os.name != "nt":
        return Path(r"C:\Windows") / "System32"
    import ctypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetSystemDirectoryW.argtypes = (ctypes.c_wchar_p, ctypes.c_uint)
    kernel.GetSystemDirectoryW.restype = ctypes.c_uint
    buffer = ctypes.create_unicode_buffer(32768)
    length = kernel.GetSystemDirectoryW(buffer, len(buffer))
    if not 0 < length < len(buffer):
        raise ctypes.WinError(ctypes.get_last_error())
    return Path(buffer.value)


def powershell_command(argv: list[str]) -> str:
    """argv as one line to paste into PowerShell: the call operator and every argument in single quotes (a quote
    doubled), so a path with &; $ ` or spaces is taken as it is."""
    return "& " + " ".join("'" + part.replace("'", "''") + "'" for part in argv)


def grant_access(vhdx: Path, sid: str) -> dict:
    """grant_command run here, without asking for administrator rights: enough when this user may change the
    file's access list (its owner). What icacls did."""
    path = Path(vhdx)
    if not path.is_file():
        raise ValueError(f"Not a WSL disk file: {path}")
    argv = grant_command(path, sid)
    result = subprocess.run(argv, capture_output=True, timeout=120, stdin=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    output = result.stdout + result.stderr
    try:
        text = output.decode("oem", "replace")  # icacls writes the console code page
    except LookupError:  # the "oem" codec exists on Windows only
        text = output.decode("utf-8", "replace")
    return {"argv": argv, "exit_code": result.returncode, "output": text.strip()}


def run_elevated(executable, arguments: list[str], *, timeout: float = 300) -> int:
    """Run a program as administrator and wait for it (Windows only): Windows shows its administrator prompt
    (UAC). Its exit code. PermissionError when the prompt is declined; TimeoutError when the program does not
    end in time (it is left running)."""
    import ctypes
    from ctypes import wintypes

    class ShellExecuteInfo(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG), ("hwnd", wintypes.HWND),
                    ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
                    ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
                    ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
                    ("dwHotKey", wintypes.DWORD), ("hIconOrMonitor", wintypes.HANDLE),
                    ("hProcess", wintypes.HANDLE)]

    shell = ctypes.WinDLL("shell32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    shell.ShellExecuteExW.argtypes = (ctypes.POINTER(ShellExecuteInfo),)
    shell.ShellExecuteExW.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    info = ShellExecuteInfo(cbSize=ctypes.sizeof(ShellExecuteInfo), fMask=0x40 | 0x100,  # keep the process; wait
                            lpVerb="runas", lpFile=str(executable),
                            lpParameters=subprocess.list2cmdline([str(argument) for argument in arguments]),
                            lpDirectory=str(Path(executable).parent), nShow=0)
    if not shell.ShellExecuteExW(ctypes.byref(info)):
        error = ctypes.get_last_error()
        if error == CANCELLED:
            raise PermissionError("The administrator prompt was declined")
        raise ctypes.WinError(error)
    if not info.hProcess:
        raise OSError("Windows started the program without a process handle")
    try:
        if kernel.WaitForSingleObject(info.hProcess, int(timeout * 1000)) != 0:
            raise TimeoutError(f"{Path(executable).name} did not end within {timeout:.0f} s")
        code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(info.hProcess, ctypes.byref(code)):
            raise ctypes.WinError(ctypes.get_last_error())
        return code.value
    finally:
        kernel.CloseHandle(info.hProcess)
