"""How the window of a program starts: seen at once and whole, one window for each program of a MetaPool folder.

A second start shows the window that is open; «New window» opens another on purpose.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
import subprocess
import sys
import tkinter as tk
from tkinter import messagebox
import traceback
from typing import Callable

from metapool.core.winpaths import public_path
from metapool.gui import i18n, smooth, theme
from metapool.gui.i18n import t

ACTIVATE_FILE = "work/.activate-window"     # asks the open window to show itself; another program's: with its name
LOCK_FILE = "work/.window-lock"
NEW_WINDOW_ENV = "METAPOOL_NEW_WINDOW"


def _of(program: str, name: str) -> str:
    """MetaPool's own names have no program in them: windows of an older version in the folder know them so."""
    return name if program == "MetaPool" else f"{name}-{program}"


def activation_file(project_root: Path, program: str = "MetaPool") -> Path:
    return Path(project_root) / _of(program, ACTIVATE_FILE)


def instance_lock(project_root: Path, program: str = "MetaPool"):
    """(handle, already_open) of the one-window lock of a program in this MetaPool folder.

    A named mutex on Windows, a lock on a file of the folder on Linux; the system releases both
    when the process ends, so a crashed window never blocks the next start."""
    if os.name != "nt":
        import fcntl
        target = Path(project_root) / _of(program, LOCK_FILE)
        target.parent.mkdir(parents=True, exist_ok=True)
        handle = target.open("a")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return handle, True
        except OSError:      # a network folder without locks: every start opens
            pass
        return handle, False
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    handle = kernel32.CreateMutexW(None, False, instance_lock_name(project_root, program))
    return handle, bool(handle) and ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS


def release_lock(handle) -> None:
    """Let go of the one-window lock before the process ends."""
    if os.name != "nt":
        handle.close()
    elif handle:
        import ctypes
        from ctypes import wintypes
        ctypes.WinDLL("kernel32").CloseHandle(wintypes.HANDLE(handle))


def instance_lock_name(project_root: Path, program: str = "MetaPool") -> str:
    """The name of the one-window mutex of a program (run() passes the folder resolved)."""
    import hashlib
    key = hashlib.sha256(str(project_root).casefold().encode("utf-8")).hexdigest()[:24]
    return f"Local\\{program}-window-" + key


def ask_open_window_to_show(project_root: Path, program: str = "MetaPool") -> None:
    """A second start shows the open window instead of opening another one."""
    target = activation_file(project_root, program)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(str(os.getpid()), encoding="ascii")


def asked_to_show(project_root: Path, program: str = "MetaPool") -> bool:
    """Whether another start has asked for this window since the last look."""
    try:
        activation_file(project_root, program).unlink()
        return True
    except OSError:
        return False


def command(project_root: Path, program: str = "MetaPool") -> list[str]:
    """What opens the window of a program of this folder, the way this one was started."""
    flags = (["-I"] if sys.flags.isolated else []) + (["-B"] if sys.dont_write_bytecode else [])
    launcher = Path(sys.argv[0]) if sys.argv and sys.argv[0] else None
    if program == "MetaPool" and launcher is not None and launcher.suffix != ".pyw":
        return [sys.executable, *flags, "-m", "metapool"]       # from the sources
    bootstrap = Path(project_root) / "scripts" / "portable_bootstrap.py"
    if bootstrap.is_file():  # portable folder: the same folder check as the program's .exe
        return [sys.executable, *flags, str(bootstrap), "--launch", *([] if program == "MetaPool" else ["--app", program])]
    launcher = Path(project_root) / "scripts" / (program + ".pyw")  # the Linux release; in the sources beside src
    return [sys.executable, *flags, str(launcher if launcher.is_file() else Path(project_root) / (program + ".pyw"))]


def open_program(project_root: Path, program: str, *, another: bool = False) -> None:
    """In a window of its own, in the language this window shows. One that is open already shows itself;
    ``another``: a second window of the program, on purpose."""
    folder = public_path(project_root)
    environment = {**os.environ, "METAPOOL_LANGUAGE": i18n.language()}
    if another:
        environment[NEW_WINDOW_ENV] = "1"
    quiet = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    subprocess.Popen(command(folder, program), cwd=str(folder), close_fds=True, env=environment, **quiet)


def first_shown() -> None:
    """The window is there: the card that a long check of the folder shows before it (portable_bootstrap.py) goes."""
    card = sys.modules.pop("metapool_start_card", None)
    if card is not None:
        card.close()


class Unexpected:
    """An error that nobody foresaw, in anything the window does (Tk's report_callback_exception): all of it goes to the
    log, and the user is told once. The same one again is said in the bar alone (``say``): from a timer that fails at every
    beat its box was back as soon as it was closed."""

    def __init__(self, root: tk.Tk, program: str, say: Callable[[str], None]):
        self.root, self.program, self.say = root, program, say
        self.seen: dict[tuple, int] = {}
        self.open = False

    def __call__(self, kind, error, trace) -> None:
        last = traceback.extract_tb(trace)[-1:]
        same = (kind, *[(frame.filename, frame.lineno) for frame in last])
        times = self.seen[same] = self.seen.get(same, 0) + 1
        if times & (times - 1) == 0:        # the 1st, 2nd, 4th, 8th…: ten a second would fill the log
            logging.getLogger("metapool.gui").error("GUI callback failed (%d)", times, exc_info=(kind, error, trace))
        meant = isinstance(error, (OSError, RuntimeError, ValueError)) and str(error)     # these say in words what is wrong
        text = i18n.runtime(meant) if meant else t("Unexpected error: {error}", error=f"{kind.__name__}: {error}")
        self.say(text)
        if times > 1 or self.open:
            return
        log = next((handler.baseFilename for handler in logging.getLogger().handlers
                    if isinstance(handler, logging.FileHandler)), None)
        self.open = True
        try:
            messagebox.showerror(self.program, text + ("\n\n" + t("The details are in the log: {path}", path=public_path(Path(log)))
                                                       if log else ""), parent=self.root)
        finally:
            self.open = False


def opening_size(root: tk.Tk) -> None:
    """The size a program's window opens with, and the smallest one it can have (after ``theme.apply``)."""
    (width, height), (least_width, least_height) = theme.px(1180, 900), theme.px(960, 640)
    width = max(800, min(width, root.winfo_screenwidth() - 80))
    height = max(550, min(height, root.winfo_screenheight() - 110))
    root.minsize(min(least_width, width), min(least_height, height))
    root.geometry(f"{width}x{height}")


def run(project_root: Path, make: Callable[[tk.Tk], object], program: str = "MetaPool") -> int:
    """Open the window that ``make(root)`` fills, and return when it is closed."""
    lock, already_open = instance_lock(project_root, program)
    if already_open and os.environ.pop(NEW_WINDOW_ENV, None) != "1":
        release_lock(lock)
        ask_open_window_to_show(project_root, program)
        lock, already_open = instance_lock(project_root, program)
        if already_open:
            first_shown()
            logging.info("Another %s window is open; asked it to show itself", program)
            return 0
        asked_to_show(project_root, program)        # it was closing, and has gone: nobody would read the request
    os.environ.pop(NEW_WINDOW_ENV, None)
    root = tk.Tk()
    root.withdraw()
    make(root)
    smooth.show(root)
    first_shown()
    logging.info("GUI ready title=%s", root.title())
    root.mainloop()
    release_lock(lock)
    if not already_open and asked_to_show(project_root, program):       # when it was gone already: open it again
        subprocess.Popen(command(public_path(project_root), program), cwd=str(public_path(project_root)), close_fds=True)
    return 0
