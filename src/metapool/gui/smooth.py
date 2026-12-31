"""Windows, pages and changes shown whole.

Every Tk widget is a small window that draws itself when Tk is idle, so by Tk's plain way a page comes up part by part in
sight of the user: 10–20 half-drawn pictures in 0.1–0.4 s. Here a thing is drawn first and seen after that:

- ``show(window)`` — a new window is laid out and painted while Windows keeps it off the screen («cloaked»);
- ``Pages`` — the pages of a window lie one above another, each in a surface of its own (a «layered» child window). All
  of them are painted all the time; another page is one change of its opacity, so nothing is drawn when it opens;
- ``held(widget)`` — a picture of what is seen now lies above while something below it changes;
- ``drawn(widget, …)`` — a small change is painted at its end, without such a picture.

Only Windows has these surfaces. Elsewhere, where Windows refuses, or with METAPOOL_PLAIN_WINDOWS=1, the same calls show
things in Tk's plain way.
"""

from __future__ import annotations

from contextlib import contextmanager
import os
import time
import tkinter as tk
from tkinter import ttk

PLAIN = "METAPOOL_PLAIN_WINDOWS"
LONGEST = 1.5       # seconds a window is painted out of sight at most

_native = None      # the Windows functions, once they were looked for (False: there are none)


class _Native:
    """The functions of Windows that this module needs."""

    CLOAK, LAYERED, EX_STYLE, ALPHA = 13, 0x00080000, -20, 2

    def __init__(self):
        import ctypes
        from ctypes import wintypes as w
        self.ctypes, self.w = ctypes, w
        user, gdi, dwm = (ctypes.WinDLL(name, use_last_error=True) for name in ("user32", "gdi32", "dwmapi"))
        self.user, self.gdi, self.dwm = user, gdi, dwm
        for function, result, arguments in (
                (user.GetWindowLongPtrW, ctypes.c_ssize_t, (w.HWND, ctypes.c_int)),
                (user.SetWindowLongPtrW, ctypes.c_ssize_t, (w.HWND, ctypes.c_int, ctypes.c_ssize_t)),
                (user.SetLayeredWindowAttributes, w.BOOL, (w.HWND, w.COLORREF, ctypes.c_ubyte, w.DWORD)),
                (user.GetDC, w.HDC, (w.HWND,)), (user.ReleaseDC, ctypes.c_int, (w.HWND, w.HDC)),
                (gdi.BitBlt, w.BOOL, (w.HDC, *[ctypes.c_int] * 4, w.HDC, *[ctypes.c_int] * 2, w.DWORD)),
                (gdi.GdiFlush, w.BOOL, ()), (dwm.DwmFlush, ctypes.c_long, ()),
                (user.MonitorFromPoint, w.HANDLE, (w.POINT, w.DWORD)), (user.GetMonitorInfoW, w.BOOL, (w.HANDLE, ctypes.c_void_p)),
                (dwm.DwmSetWindowAttribute, ctypes.c_long, (w.HWND, w.DWORD, ctypes.c_void_p, w.DWORD))):
            function.restype, function.argtypes = result, arguments

    def cloak(self, window: tk.Misc, on: bool) -> bool:
        value = self.ctypes.c_int(on)
        return self.dwm.DwmSetWindowAttribute(int(window.wm_frame(), 16), self.CLOAK, self.ctypes.byref(value),
                                              self.ctypes.sizeof(value)) == 0

    def layer(self, widget: tk.Misc, opacity: int) -> bool:
        """Give a child window a surface of its own with this opacity (0: painted, never seen)."""
        handle = widget.winfo_id()
        style = self.user.GetWindowLongPtrW(handle, self.EX_STYLE)
        if not style & self.LAYERED:
            self.user.SetWindowLongPtrW(handle, self.EX_STYLE, style | self.LAYERED)
        return bool(self.user.SetLayeredWindowAttributes(handle, 0, opacity, self.ALPHA))

    def picture(self, widget: tk.Misc, cover: tk.Misc) -> bool:
        """Copy what the screen shows of a widget onto the cover that lies above it."""
        screen, target = self.user.GetDC(None), self.user.GetDC(cover.winfo_id())
        try:
            return bool(self.gdi.BitBlt(target, 0, 0, widget.winfo_width(), widget.winfo_height(), screen,
                                        widget.winfo_rootx(), widget.winfo_rooty(), 0x00CC0020))      # SRCCOPY
        finally:
            self.user.ReleaseDC(None, screen)
            self.user.ReleaseDC(cover.winfo_id(), target)
            self.gdi.GdiFlush()

    def composed(self) -> None:
        """Wait until the screen shows what was asked for so far (one frame)."""
        self.dwm.DwmFlush()

    def work_area(self, x: int, y: int) -> tuple[int, int, int, int] | None:
        """What the taskbar leaves free of the monitor nearest to this point."""
        info = (self.w.DWORD * 10)(40)      # MONITORINFO: its size, the monitor, its free part, a flag
        if not self.user.GetMonitorInfoW(self.user.MonitorFromPoint(self.w.POINT(x, y), 2), info):
            return None
        return tuple(self.ctypes.c_long(value).value for value in info[5:9])


def native() -> _Native | None:
    global _native
    if _native is None:
        _native = False
        if os.name == "nt" and not os.environ.get(PLAIN):
            try:
                _native = _Native()
            except (AttributeError, OSError):
                pass
    return _native or None


def settle(widget: tk.Misc, longest: float = LONGEST) -> None:
    """Lay out and paint everything that waits for it, now. Timers do not run meanwhile."""
    import _tkinter
    what = _tkinter.WINDOW_EVENTS | _tkinter.IDLE_EVENTS | _tkinter.DONT_WAIT
    until = time.monotonic() + longest
    while widget.tk.dooneevent(what) and time.monotonic() < until:
        pass


def screen(widget: tk.Misc, x: int, y: int) -> tuple[int, int, int, int]:
    """Where a window that belongs to this point may lie: left, top, right, bottom. With two monitors it is the one with the
    point: Tk's own numbers are those of the first monitor, or of both together."""
    windows = native()
    left, top = widget.winfo_vrootx(), widget.winfo_vrooty()
    return (windows.work_area(x, y) if windows is not None else None) or (
        left, top, left + widget.winfo_vrootwidth(), top + widget.winfo_vrootheight() - 40)


def show(window: tk.Misc, *, focus: bool = True) -> None:
    """Show a withdrawn window when all of it is painted."""
    window.update_idletasks()
    windows = native()
    hidden = bool(windows) and windows.cloak(window, True)
    try:
        window.deiconify()
        if hidden:
            settle(window)
    finally:
        if hidden and window.winfo_exists():
            windows.composed()
            windows.cloak(window, False)
    if focus and window.winfo_exists():
        window.lift()
        take_keys(window)


def take_keys(window: tk.Misc) -> None:
    """Give this window the keyboard. Tk's «focus -force» reads which window has it on the screen, and on X11 it falls
    when that window has been closed meanwhile (Tk keeps a pointer to it); a plain focus puts this one there instead, and
    while the program has the keyboard that is all a window of its own needs. Forced only when another program has it."""
    try:
        window.focus_set()
        if window.winfo_exists() and not window.focus_displayof():
            window.focus_force()
    except tk.TclError:
        pass


def front(window: tk.Misc) -> None:
    """Bring a window above the others: another start of the program has asked for it."""
    try:
        if window.state() == "withdrawn":
            show(window)
        window.deiconify()
        window.lift()
        window.attributes("-topmost", True)
        window.after(300, lambda: window.attributes("-topmost", False))
        take_keys(window)
    except tk.TclError:
        pass


def dialog(parent: tk.Misc, title: str, *, grab: bool = False, size: tuple[int, int] | None = None) -> tk.Toplevel:
    """A window above ``parent``, seen when the code that fills it is done: whole, and over the middle of its parent.
    ``grab``: the program's other windows wait until it is closed. ``size``: it keeps this size when more is put into
    it later; without one it grows with what it shows."""
    window = tk.Toplevel(parent)
    window.withdraw()
    window.title(title)
    if parent.winfo_toplevel().winfo_viewable():      # a transient of a hidden window would stay hidden with it
        window.transient(parent)
    window.after_idle(lambda: _open_dialog(window, parent, grab, size))
    return window


def _open_dialog(window: tk.Toplevel, parent: tk.Misc, grab: bool, size: tuple[int, int] | None) -> None:
    if not window.winfo_exists():
        return
    window.update_idletasks()
    over = parent.winfo_toplevel()
    left, top, right, bottom = screen(over, over.winfo_rootx() + over.winfo_width() // 2, over.winfo_rooty() + over.winfo_height() // 2)
    width, height = size or (window.winfo_reqwidth(), window.winfo_reqheight())
    if size:
        width, height = min(width, right - left - 32), min(height, bottom - top - 60)
        window.geometry(f"{width}x{height}")
    if over.winfo_viewable():
        x = over.winfo_rootx() + (over.winfo_width() - width) // 2
        y = over.winfo_rooty() + (over.winfo_height() - height) // 3
        x, y = max(left + 8, min(x, right - width - 8)), max(top + 8, min(y, bottom - height - 40))       # 40: its title is above it
        window.geometry(f"+{x}+{y}")
    show(window)
    if grab and window.winfo_exists():
        _grab(window, window.grab_current())


def _grab(window: tk.Toplevel, before: tk.Misc | None, left: int = 50) -> None:
    """The other windows wait from now on. X11 refuses it until the desktop has put this one on the screen, so it is asked again,
    unless another dialog has taken its turn since (`before`: the one that had it when this one opened)."""
    if not window.winfo_exists() or window.grab_current() not in (None, before):
        return
    try:
        window.grab_set()
    except tk.TclError:
        if left:
            window.after(100, _grab, window, before, left - 1)


class Pages(ttk.Frame):
    """The pages of a window, one in sight. The calls are those of ttk.Notebook that the windows use."""

    FOLLOW_MS = 160     # the pages out of sight take a new size when the window has kept it this long

    def __init__(self, parent: tk.Misc, *, style: str = "TFrame", padding: tuple[int, int] = (0, 0)):
        super().__init__(parent, style=style)
        self._padding = padding
        self._pages: dict[str, tuple[tk.Misc, str]] = {}
        self._now: str | None = None
        self._layers = native()
        self._size = (0, 0)
        self._sizes: dict[str, tuple[int, int]] = {}
        self._waiting: str | None = None
        if self._layers is None:
            self.columnconfigure(0, weight=1)
            self.rowconfigure(0, weight=1)
        else:
            _tab_key(self)
            self.bind("<Configure>", self._resized)
            self.bind("<Destroy>", lambda event: self._forget_timer() if event.widget is self else None, add="+")

    # ---- as ttk.Notebook
    def add(self, page: tk.Misc, text: str = "") -> None:
        self._pages[str(page)] = page, text
        if self._layers is not None and not self._layers.layer(page, 0):
            self._plain()       # Windows refused: the pages are shown and hidden as elsewhere
        if self._layers is not None:
            page.place(x=0, y=0, width=1, height=1)
            self._sizes[str(page)] = (1, 1)
        if self._now is None:
            self.select(page)

    def tabs(self) -> tuple[str, ...]:
        return tuple(self._pages)

    def shown(self) -> tk.Misc | None:
        """The page in sight."""
        return self._pages[self._now][0] if self._now is not None else None

    def tab(self, page, option: str = "text") -> str:
        return self._pages[str(page)][1]

    def index(self, page) -> int:
        return list(self._pages).index(str(page))

    def select(self, page=None) -> str | None:
        if page is None:
            return self._now or ""
        name = self.tabs()[page] if isinstance(page, int) else str(page)
        chosen, before = self._pages[name][0], self._now
        if name == before:
            return None
        self._now = name
        if before is not None and self.hides(str(self.tk.call("focus", "-lastfor", self._w))):      # also while another window has the keys
            self.focus_set()        # what is typed next is not for a page out of sight
        if self._layers is None:
            chosen.grid(row=0, column=0, sticky="nsew", padx=self._padding[0], pady=self._padding[1])
            if before is not None:
                self._pages[before][0].grid_remove()
            self.event_generate("<<NotebookTabChanged>>")
        else:
            self._take(name)
            chosen.lift()
            self.event_generate("<<NotebookTabChanged>>")       # what else changes with the page (the menu, the bar) goes first,
            self.update_idletasks()         # and all of it is drawn before the page is seen: one change to the eye
            self._layers.layer(self._pages[self._now][0], 255)
            if before not in (None, self._now):
                self._layers.layer(self._pages[before][0], 0)
        return None

    # ---- the surfaces
    def _plain(self) -> None:
        """No surfaces after all."""
        for page, _ in self._pages.values():
            page.place_forget()
        self._layers = None
        self.unbind("<Configure>")
        self._forget_timer()
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        now, self._now = self._now, None
        if now is not None:
            self.select(self._pages[now][0])

    def _take(self, name: str) -> bool:
        """Give a page the size of the place; whether it had another one."""
        if self._sizes.get(name) == self._size or self._size == (0, 0):
            return False
        (width, height), (side, above) = self._size, self._padding
        self._pages[name][0].place(x=side, y=above, width=max(1, width - 2 * side), height=max(1, height - above))
        self._sizes[name] = self._size
        return True

    def _resized(self, event) -> None:
        if event.widget is not self or (event.width, event.height) == self._size:
            return
        self._size = event.width, event.height
        if self._now is not None:
            self._take(self._now)
        self._forget_timer()
        self._waiting = self.after(self.FOLLOW_MS, self._follow)

    def _follow(self) -> None:
        """The pages out of sight, one at a time: the window answers in between."""
        self._waiting = None
        for name in self._pages:
            if self._take(name):
                self._waiting = self.after(10, self._follow)
                return

    def _forget_timer(self) -> None:
        if self._waiting is not None:
            self.after_cancel(self._waiting)
            self._waiting = None

    def hides(self, widget_name: str) -> bool:
        """Whether a widget lies in a page that is not in sight (to Tk such a page is as visible as the other)."""
        return any(widget_name == name or widget_name.startswith(name + ".") for name in self._pages if name != self._now)


def _tab_key(pages: Pages) -> None:
    """The Tab key leaves out what lies in a page out of sight."""
    root = pages._root()
    known = getattr(root, "_metapool_pages", None)
    if known is None:
        known = root._metapool_pages = []
        root.tk.createcommand("metapool_out_of_sight", lambda name: int(any(
            one.winfo_exists() and one.hides(name) for one in known)))
        root.tk.eval("""
            catch {tk::FocusOK .}
            rename ::tk::FocusOK ::tk::FocusOK_of_tk
            proc ::tk::FocusOK {w} {
                if {[metapool_out_of_sight $w]} {return 0}
                return [::tk::FocusOK_of_tk $w]
            }""")
    known.append(pages)


_held: set[str] = set()     # the widgets a picture lies above now


@contextmanager
def held(widget: tk.Misc):
    """Keep what a page or a whole window shows in sight while it is changed; then the changed one is seen at once."""
    windows, name = native(), str(widget)
    if windows is None or name in _held or not widget.winfo_viewable():
        yield
        return
    top = widget.winfo_toplevel()
    cover = tk.Frame(top, background="", borderwidth=0, highlightthickness=0, cursor="")
    try:
        ready = _cover(windows, widget, top, cover)
    except (OSError, tk.TclError):
        ready = False
    _held.add(name)
    try:
        yield
        if ready and widget.winfo_exists():
            settle(widget)
    finally:
        _held.discard(name)
        try:
            cover.destroy()
        except tk.TclError:
            pass


@contextmanager
def drawn(*widgets: tk.Misc):
    """For a small change in sight: what has come, gone or moved in these widgets is painted at the end of it. Windows asks
    for that a moment later, and until then half of a button that is gone stays there."""
    yield
    if native() is not None and widgets[0].winfo_viewable():
        widgets[0].update_idletasks()
        for widget in widgets:
            widget.event_generate("<Expose>")
        widgets[0].update_idletasks()


def _cover(windows: _Native, widget: tk.Misc, top: tk.Misc, cover: tk.Frame) -> bool:
    if not windows.layer(cover, 0):
        return False
    cover.place(x=widget.winfo_rootx() - top.winfo_rootx(), y=widget.winfo_rooty() - top.winfo_rooty(),
                width=widget.winfo_width(), height=widget.winfo_height())
    cover.lift()
    settle(cover)
    if not windows.picture(widget, cover):
        return False
    windows.layer(cover, 255)
    windows.composed()
    return True
