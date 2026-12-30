"""Run a command on a Windows desktop of its own: its windows are real ones, and nobody sees them.

usage: python tests/out_of_sight.py COMMAND [ARGUMENT ...]

The tests open hundreds of windows, and each came up in front of whoever worked at the PC meanwhile. The output, the exit
status and the end are the command's own: when this process is stopped, what it started ends with it. Elsewhere than on
Windows, or where Windows refuses a desktop, the command is simply run.
"""
import os
import shutil
import subprocess
import sys

DESKTOP = "metapool-tests"


def run(command: list[str]) -> int:
    if os.name != "nt":
        return subprocess.call(command)
    import ctypes
    from ctypes import wintypes as w

    class Startup(ctypes.Structure):
        _fields_ = [("cb", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR),
                    *[(name, w.DWORD) for name in ("x", "y", "width", "height", "columns", "rows", "fill", "flags")],
                    ("show", w.WORD), ("more", w.WORD), ("bytes", ctypes.c_void_p),
                    ("input", w.HANDLE), ("output", w.HANDLE), ("error", w.HANDLE)]

    class Started(ctypes.Structure):
        _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("process_id", w.DWORD), ("thread_id", w.DWORD)]

    class Limits(ctypes.Structure):     # JOBOBJECT_EXTENDED_LIMIT_INFORMATION; only the flags matter here
        _fields_ = [("times", ctypes.c_int64 * 2), ("flags", w.DWORD), ("sets", ctypes.c_size_t * 2), ("processes", w.DWORD),
                    ("affinity", ctypes.c_size_t), ("classes", w.DWORD * 2), ("counters", ctypes.c_uint64 * 6),
                    ("memory", ctypes.c_size_t * 4)]

    user, kernel = ctypes.WinDLL("user32", use_last_error=True), ctypes.WinDLL("kernel32", use_last_error=True)
    user.CreateDesktopW.restype = kernel.CreateJobObjectW.restype = kernel.GetStdHandle.restype = w.HANDLE
    desktop = user.CreateDesktopW(DESKTOP, None, None, 0, 0x10000000, None)      # GENERIC_ALL; one there already is opened
    if not desktop:
        return subprocess.call(command)
    job, limits = w.HANDLE(kernel.CreateJobObjectW(None, None)), Limits(flags=0x2000)       # ends with this process
    kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
    streams = [kernel.GetStdHandle(w.DWORD(number)) for number in (-10, -11, -12)]
    for stream in streams:
        kernel.SetHandleInformation(w.HANDLE(stream), 1, 1)
    startup = Startup(desktop=DESKTOP, flags=0x100, input=streams[0], output=streams[1], error=streams[2])
    startup.cb, started = ctypes.sizeof(startup), Started()
    program = os.path.abspath(shutil.which(command[0]) or command[0])
    line = ctypes.create_unicode_buffer(subprocess.list2cmdline([program, *command[1:]]))
    if not kernel.CreateProcessW(None, line, None, None, True, 4, None, None, ctypes.byref(startup), ctypes.byref(started)):
        raise ctypes.WinError(ctypes.get_last_error())
    kernel.AssignProcessToJobObject(job, w.HANDLE(started.process))
    kernel.ResumeThread(w.HANDLE(started.thread))
    while kernel.WaitForSingleObject(w.HANDLE(started.process), 200) == 0x102:       # in short waits: Ctrl+C is heard
        pass
    code = w.DWORD()
    kernel.GetExitCodeProcess(w.HANDLE(started.process), ctypes.byref(code))
    return code.value


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    raise SystemExit(run(sys.argv[1:]))
