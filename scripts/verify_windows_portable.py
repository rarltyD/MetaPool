"""Verify the portable GUI's initial payload or launch its unchanged .pyw.

This script is also copied as scripts/portable_bootstrap.py inside a Windows folder.
SHA-256 proves consistency with this local manifest, not publisher identity.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, wait
import ctypes
import hashlib
import json
import ntpath
import os
from pathlib import Path, PurePosixPath
import re
import runpy
import stat
import sys
import time

PROTOCOL = "metapool-windows-portable-v1"
# These three only start this check (native/launcher/launcher.cs). An antivirus program or a rule of the PC may take
# them away; the window then opens from tools/MetaPool.cmd. One that is here must be the release's own.
MAY_BE_ABSENT = {"MetaPool.exe", "MetaCleaner.exe", "MetaGenus.exe"}
# a window opens at once. When one starts, a file read before (work/folder-check.json) that still has its size and
# its dates is not read again, for a week; every start looks at every file, and reads the few small ones of the folder
# itself (the programs) each time. The Linux image and packages, nine tenths of the folder, are for the installer:
# Install-MetaPool.cmd reads all of the folder each time, so a start sees their size.
FOR_THE_INSTALLER = re.compile(r"linux/[^/]+\.(?:wsl|tar)")
READ_BEFORE = "work/folder-check.json"
READ_AGAIN_AFTER = 7 * 24 * 3600


def io_path(value):
    """Bootstrap-only conversion; no application module is imported before verify."""
    if os.name != "nt":
        return Path(value)
    value = str(value)
    if value.startswith("\\\\?\\"):
        tail = value[4:]
        if tail[:4].casefold() == "unc\\":
            value = "\\\\" + tail[4:]
        elif re.fullmatch(r"[A-Za-z]:\\.*", tail, re.DOTALL):
            value = tail
        else:
            raise ValueError("Unsupported portable device path")
    if value.startswith(("\\\\.\\", "\\??\\")):
        raise ValueError("Unsupported portable device path")
    value = ntpath.normpath(os.path.abspath(value))
    drive, tail = ntpath.splitdrive(value)
    if re.fullmatch(r"[A-Za-z]:", drive) and tail.startswith("\\"):
        return Path("\\\\?\\" + value)
    if (drive.startswith("\\\\") and len(drive.split("\\")) == 4
            and all(drive.split("\\")[2:])):
        return Path("\\\\?\\UNC\\" + value[2:])
    raise ValueError("Portable I/O requires a local drive or UNC file path")


def sha256(path):
    digest = hashlib.sha256()
    with open(io_path(path), "rb", buffering=0) as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def safe_relative(value):
    if not isinstance(value, str):
        raise ValueError("Package inventory path must be text")
    path = PurePosixPath(value)
    if (not value or "\\" in value or ":" in value or path.is_absolute()
            or any(part in {"", ".", ".."} for part in value.split("/"))
            or any(ord(char) < 32 for char in value)
            or any(part.endswith((".", " ")) or re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", part, re.IGNORECASE)
                   for part in value.split("/"))):
        raise ValueError("Unsafe package path: " + value)
    return path


def is_link(state):
    """A symbolic link, a junction or another reparse point."""
    return stat.S_ISLNK(state.st_mode) or bool(getattr(state, "st_file_attributes", 0) & 0x400)


def contained_folder(root, folder, plain):
    """Refuse a folder that is a link, lies in one or leads out of ``root``; ``plain`` are those found in order before."""
    if folder in plain:
        return
    if folder != root:
        contained_folder(root, folder.parent, plain)
    if is_link(os.lstat(folder)):
        raise ValueError("Portable payload contains a link: " + str(folder))
    if not folder.resolve(strict=True).is_relative_to(root):
        raise ValueError("Portable payload lies outside its folder: " + str(folder))
    plain.add(folder)


def contained_regular(root, relative, plain=None):
    """The path of a file of the folder and its state; ``plain``: see contained_folder."""
    root = io_path(root)
    path = root / safe_relative(relative)
    contained_folder(root, path.parent, set() if plain is None else plain)
    state = os.lstat(path)
    if is_link(state):
        raise ValueError("Portable payload contains a link: " + relative)
    if not stat.S_ISREG(state.st_mode):
        raise ValueError("Portable payload is not a contained regular file: " + relative)
    return path, state


def listed(folder, tops):
    """({name: (size, date changed, date made)}, the links) below ``tops``, of the folder's listings: no file is opened."""
    files, links = {}, []
    waiting = [(folder / top, top + "/") for top in tops]
    while waiting:
        place, prefix = waiting.pop()
        if is_link(os.lstat(place)):
            links.append(prefix[:-1])
            continue
        with os.scandir(place) as entries:
            for entry in entries:
                state = entry.stat(follow_symlinks=False)
                if is_link(state):
                    links.append(prefix + entry.name)
                elif stat.S_ISDIR(state.st_mode):
                    waiting.append((folder / (prefix + entry.name), prefix + entry.name + "/"))
                else:
                    files[prefix + entry.name] = (state.st_size, state.st_mtime_ns, state.st_ctime_ns)
    return files, links


def read_before(folder, manifest_digest):
    """What an earlier start read and found whole: ({name: its size and dates}, when it read all of it)."""
    try:
        known = json.loads((folder / READ_BEFORE).read_text(encoding="utf-8"))
        if (known["manifest_sha256"], known["folder"]) == (manifest_digest, str(folder)) \
                and 0 <= time.time() - known["read"] < READ_AGAIN_AFTER:
            return {name: tuple(state) for name, state in known["files"].items()}, known["read"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return {}, time.time()


def remember(folder, manifest_digest, files, read):
    target = folder / READ_BEFORE
    new = target.with_name(f"{target.name}.{os.getpid()}.new")
    try:
        target.parent.mkdir(exist_ok=True)
        new.write_text(json.dumps({"manifest_sha256": manifest_digest, "folder": str(folder), "read": read, "files": files}),
                       encoding="utf-8")
        os.replace(new, target)
    except OSError:
        new.unlink(missing_ok=True)         # a folder that cannot be written to: read again next time


def verify(folder, *, initial=False, start=False, progress=None):
    """Check the folder against its manifest. ``start``: a window is about to open (see FOR_THE_INSTALLER). ``progress(share)``
    is told how much of what has to be read is read, 0 to 1, from several threads."""
    folder = io_path(folder).resolve(strict=True)
    manifest_file, _ = contained_regular(folder, "portable-manifest.json")
    manifest_bytes = manifest_file.read_bytes()
    manifest_digest = hashlib.sha256(manifest_bytes).hexdigest()
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    if manifest.get("protocol") != PROTOCOL or manifest.get("platform") != "windows-x64":
        raise ValueError("Unsupported portable manifest")
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise ValueError("Missing portable file inventory")
    immutable = set()
    mutable = set()
    for relative, pin in files.items():
        safe_relative(relative)
        if (not isinstance(pin, dict) or not isinstance(pin.get("sha256"), str)
                or len(pin["sha256"]) != 64 or not isinstance(pin.get("size_bytes"), int)
                or pin["size_bytes"] < 0 or not isinstance(pin.get("mutable_selection"), bool)):
            raise ValueError("Invalid portable file pin: " + relative)
        is_selection = relative == "wsl-worker.json" or relative.startswith("wsl-workers/")
        if pin["mutable_selection"] != is_selection:
            raise ValueError("Only worker selection receipts may be mutable: " + relative)
        (mutable if is_selection else immutable).add(relative)
    trees = {"src", "runtime"} | {relative.split("/")[0] for relative in files if "/" in relative}
    seen, links = listed(folder, sorted(tree for tree in trees if (folder / tree).is_dir()))
    known, read = read_before(folder, manifest_digest) if start else ({}, None)
    unread = []
    for relative in sorted(immutable | mutable if initial else immutable):
        if relative in MAY_BE_ABSENT and not initial and not os.path.lexists(folder / relative):
            continue
        state = seen.get(relative)
        if start and state is not None and state[0] == files[relative]["size_bytes"] and (
                known.get(relative) == state or FOR_THE_INSTALLER.fullmatch(relative)):
            continue
        unread.append(relative)
    plain, todo, done = set(), sum(files[relative]["size_bytes"] for relative in unread) or 1, []

    def check(relative):
        path, state = contained_regular(folder, relative, plain)
        if state.st_size != files[relative]["size_bytes"] or sha256(path) != files[relative]["sha256"]:
            raise ValueError("Portable file changed or was truncated: " + relative)
        if progress is not None:
            done.append(state.st_size)
            progress(sum(done) / todo)

    pool = ThreadPoolExecutor(min(8, os.cpu_count() or 1))      # SHA-256 lets other threads run
    try:
        for _ in pool.map(check, unread):       # in the order of the names: the first wrong file is the one named
            pass
    finally:
        pool.shutdown(cancel_futures=True)
    # Extra modules or DLLs can alter execution despite unchanged known files.
    for tree in ("src", "runtime"):
        inside = [name for name in links if (name + "/").startswith(tree + "/")]
        if inside:
            raise ValueError("Portable runtime/source contains a link: " + inside[0])
        if {name for name in seen if name.startswith(tree + "/")} != {name for name in immutable if name.startswith(tree + "/")}:
            raise ValueError("Extra or missing portable runtime/source files: " + tree)
    source_files = manifest.get("source_files")
    if not isinstance(source_files, dict) or not source_files:
        raise ValueError("Missing source pins")
    for relative, pin in source_files.items():
        if relative not in immutable or {key: files[relative][key] for key in ("sha256", "size_bytes")} != pin:
            raise ValueError("Source inventory differs from payload: " + relative)
    digest = hashlib.sha256(json.dumps(source_files, sort_keys=True).encode()).hexdigest()
    if digest != manifest.get("source_manifest_sha256"):
        raise ValueError("Source manifest digest differs")
    if start and any(relative in seen for relative in unread):
        remember(folder, manifest_digest, {name: seen[name] for name in sorted(immutable) if name in seen
                                           and not FOR_THE_INSTALLER.fullmatch(name)}, read)
    return {"passed": True, "verified_files": len(immutable) + (len(mutable) if initial else 0),
            "read_files": len(unread), "mutable_worker_selection_files": len(mutable), "initial_selection_verified": initial,
            "manifest_sha256": manifest_digest, "source_manifest_sha256": digest,
            "application": manifest["application"], "runtime": manifest["runtime"]}


class Card:
    """A small card in the middle of the screen while the files are read: the name of the program, and how much is read.
    Windows itself draws it, so nothing of the folder but Python runs before the check is done. It stays until the
    program's window is there (metapool.gui.start.first_shown)."""

    AFTER = 0.35        # seconds: a check that takes less shows none
    SIZE = 300, 92
    NAMES = {"MetaPool": ("Pool", "blue"), "MetaCleaner": ("Cleaner", "cleaner"), "MetaGenus": ("Genus", "genus")}
    # the window's own colours (metapool.gui.theme), which must not be imported yet
    LOOKS = {"light": {"page": "#f6f7f5", "line": "#c6cdc2", "nav": "#d2dad0", "accent": "#24693f", "brand": "#24693f",
                       "blue": "#285a9b", "cleaner": "#1f6178", "genus": "#6a3d9a"},
             "dark": {"page": "#121514", "line": "#414a44", "nav": "#2d3530", "accent": "#2a7f4e", "brand": "#54bd80",
                      "blue": "#7fb0ea", "cleaner": "#6fc2dc", "genus": "#c3a2ec"}}

    def __init__(self, folder, app):
        from ctypes import wintypes as w
        self.app, self.share, self.window = app, 0.0, None
        try:
            look = json.loads((folder / "work/gui-settings.json").read_text(encoding="utf-8")).get("theme")
        except (OSError, ValueError, AttributeError):
            look = None
        self.colors = {role: int(color[5:7] + color[3:5] + color[1:3], 16)      # Windows counts from blue
                       for role, color in self.LOOKS[look if look == "dark" else "light"].items()}
        size, handle, number = ctypes.c_ssize_t, w.HANDLE, ctypes.c_int
        procedure = ctypes.WINFUNCTYPE(size, w.HWND, w.UINT, w.WPARAM, w.LPARAM)

        class WindowClass(ctypes.Structure):
            _fields_ = [("style", w.UINT), ("procedure", procedure), ("extra", number), ("window_extra", number),
                        ("instance", handle), ("icon", handle), ("cursor", handle), ("ground", handle),
                        ("menu", w.LPCWSTR), ("name", w.LPCWSTR)]

        class Paint(ctypes.Structure):
            _fields_ = [("context", w.HDC), ("erase", w.BOOL), ("area", w.RECT), ("rest", ctypes.c_byte * 40)]
        self.w, self.paint_state = w, Paint
        user, gdi = self.user, self.gdi = ctypes.WinDLL("user32"), ctypes.WinDLL("gdi32")
        for function, result, arguments in (
                (user.DefWindowProcW, size, (w.HWND, w.UINT, w.WPARAM, w.LPARAM)), (user.RegisterClassW, w.ATOM, (ctypes.c_void_p,)),
                (user.CreateWindowExW, w.HWND, (w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, *[number] * 4, w.HWND, handle, handle, w.LPVOID)),
                (user.LoadCursorW, handle, (handle, ctypes.c_void_p)), (user.ShowWindow, w.BOOL, (w.HWND, number)),
                (user.DestroyWindow, w.BOOL, (w.HWND,)), (user.InvalidateRect, w.BOOL, (w.HWND, ctypes.c_void_p, w.BOOL)),
                (user.BeginPaint, w.HDC, (w.HWND, ctypes.c_void_p)), (user.EndPaint, w.BOOL, (w.HWND, ctypes.c_void_p)),
                (user.FillRect, number, (w.HDC, ctypes.c_void_p, handle)), (user.PeekMessageW, w.BOOL, (ctypes.c_void_p, w.HWND, *[w.UINT] * 3)),
                (user.DispatchMessageW, size, (ctypes.c_void_p,)), (gdi.CreateSolidBrush, handle, (w.COLORREF,)),
                (gdi.CreateFontW, handle, (*[number] * 5, *[w.DWORD] * 8, w.LPCWSTR)), (gdi.SelectObject, handle, (w.HDC, handle)),
                (gdi.DeleteObject, w.BOOL, (handle,)), (gdi.SetBkMode, number, (w.HDC, number)),
                (gdi.SetTextColor, w.COLORREF, (w.HDC, w.COLORREF)), (gdi.TextOutW, w.BOOL, (w.HDC, number, number, w.LPCWSTR, number)),
                (gdi.GetTextExtentPoint32W, w.BOOL, (w.HDC, w.LPCWSTR, number, ctypes.c_void_p))):
            function.restype, function.argtypes = result, arguments
        self._procedure = procedure(self._message)      # Windows calls it: it has to live as long as the window
        self._class = WindowClass(0x20000, self._procedure, 0, 0, None, None, user.LoadCursorW(None, 32650), None, None, "MetaPoolStart")
        if not user.RegisterClassW(ctypes.byref(self._class)):
            raise OSError("no window class")
        width, height = self.SIZE
        self.font = gdi.CreateFontW(-26, 0, 0, 0, 600, 0, 0, 0, 1, 0, 0, 5, 0, "Segoe UI Semibold")
        self.window = user.CreateWindowExW(0x80, "MetaPoolStart", app, 0x80000000, (user.GetSystemMetrics(0) - width) // 2,
                                           (user.GetSystemMetrics(1) - height) * 2 // 5, width, height, None, None, None, None)
        if not self.window:
            raise OSError("no window")
        user.ShowWindow(self.window, 5)
        self.pump()

    def _message(self, window, message, wide, long):
        if message == 0x14:         # WM_ERASEBKGND: all of it is painted below
            return 1
        if message == 0x0F:         # WM_PAINT
            state = self.paint_state()
            context = self.user.BeginPaint(window, ctypes.byref(state))
            try:
                self._draw(context)
            finally:
                self.user.EndPaint(window, ctypes.byref(state))
            return 0
        return self.user.DefWindowProcW(window, message, wide, long)

    def _fill(self, context, role, *area):
        brush = self.gdi.CreateSolidBrush(self.colors[role])
        self.user.FillRect(context, ctypes.byref(self.w.RECT(*area)), brush)
        self.gdi.DeleteObject(brush)

    def _draw(self, context):
        width, height = self.SIZE
        self._fill(context, "line", 0, 0, width, height)
        self._fill(context, "page", 1, 1, width - 1, height - 1)
        self._fill(context, "nav", 28, 66, width - 28, 70)
        self._fill(context, "accent", 28, 66, 28 + int((width - 56) * self.share), 70)
        before = self.gdi.SelectObject(context, self.font)
        self.gdi.SetBkMode(context, 1)
        words = (("Meta", "brand"), self.NAMES[self.app])
        sizes = []
        for word, _ in words:
            size = self.w.SIZE()
            self.gdi.GetTextExtentPoint32W(context, word, len(word), ctypes.byref(size))
            sizes.append(size.cx)
        x = (width - sum(sizes)) // 2
        for (word, role), wide in zip(words, sizes):
            self.gdi.SetTextColor(context, self.colors[role])
            self.gdi.TextOutW(context, x, 16, word, len(word))
            x += wide
        self.gdi.SelectObject(context, before)

    def pump(self):
        message = self.w.MSG()
        while self.user.PeekMessageW(ctypes.byref(message), None, 0, 0, 1):
            self.user.DispatchMessageW(ctypes.byref(message))

    def tell(self, share):
        self.share = share
        self.user.InvalidateRect(self.window, None, False)
        self.pump()

    def close(self):
        if self.window:
            self.user.DestroyWindow(self.window)
            self.user.UnregisterClassW("MetaPoolStart", None)
            self.gdi.DeleteObject(self.font)
            self.window = None


def verify_in_sight(folder, app, **options):
    """verify() for a start: when it takes longer than a moment, a card says that the program is on its way."""
    shares = [0.0]
    pool = ThreadPoolExecutor(1)
    try:
        answer = pool.submit(verify, folder, start=True, progress=shares.append, **options)
        wait([answer], timeout=Card.AFTER)
        if not answer.done() and os.name == "nt":
            try:
                card = Card(folder, app)
            except (OSError, AttributeError, ValueError):       # never a reason not to start
                card = None
            if card is not None:
                sys.modules["metapool_start_card"] = card       # the window closes it; the end of the process does as well
                while not answer.done():
                    wait([answer], timeout=0.03)
                    card.tell(shares[-1])
        return answer.result()
    finally:
        pool.shutdown()


def own_folder():
    """The portable folder this script belongs to: it is in its scripts/."""
    return io_path(__file__).resolve().parent.parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder", type=Path, default=own_folder())
    parser.add_argument("--initial", action="store_true")
    parser.add_argument("--launch", action="store_true")
    # MetaCleaner starts its window through the same check; so does MetaGenus.
    parser.add_argument("--app", choices=("MetaPool", "MetaCleaner", "MetaGenus"), default="MetaPool")
    args = parser.parse_args()
    folder = io_path(args.folder).resolve(strict=True)
    try:
        result = verify_in_sight(folder, args.app, initial=args.initial) if args.launch else verify(folder, initial=args.initial)
        if args.launch:
            expected = folder / "runtime/python/pythonw.exe"
            if io_path(sys.executable).resolve() != expected.resolve():
                raise ValueError("Portable GUI must use its own pinned pythonw.exe")
            if not sys.flags.isolated or not sys.flags.no_site or not sys.dont_write_bytecode:
                raise ValueError("Portable Python requires isolated mode, no site, and no bytecode writes")
            os.environ["TCL_LIBRARY"] = str(folder / "runtime/python/tcl/tcl8.6")
            os.environ["TK_LIBRARY"] = str(folder / "runtime/python/tcl/tk8.6")
            os.environ.pop("TCLLIBPATH", None)
            # The app's own file identity stays MetaPool.pyw, preserving its
            # project-root calculation and unmodified launcher error behavior.
            runpy.run_path(str(folder / "scripts" / f"{args.app}.pyw"), run_name="__main__")
        else:
            print(json.dumps(result, ensure_ascii=True))
    except Exception as error:
        if args.launch and sys.platform == "win32":
            ctypes.windll.user32.MessageBoxW(None, "The MetaPool portable folder is damaged: " + str(error)
                                            + "\nExtract the complete verified folder again.", "MetaPool: folder check", 0x10)
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
