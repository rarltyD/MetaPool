"""The window of a program beside MetaPool: what MetaCleaner's and MetaGenus's have in common.

The work runs inside the MetaPool Linux system through the program's command line (--json-progress), with the Linux
system and runtime that the MetaPool window uses (wsl-worker.json). The interface language is MetaPool's: the one its
window shows when it opens the program (METAPOOL_LANGUAGE), else the saved one (work/gui-settings.json); a language
chosen here is saved there for all of them and applies at once. «Stop» closes the command's input: the command
stops its programs and publishes nothing unfinished.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Callable

from metapool.core.winpaths import io_path
from metapool.gui import i18n, icon, smooth, start, theme, widgets
from metapool.gui.i18n import t
from metapool.gui.shell import PICTURES, Shell
from metapool.platform import native

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def script(package: str) -> str:
    """Inside Linux: the runtime's own copy of the program when it is the same as this folder's (a release and the runtime
    it installed), else this folder's: a runtime without the program, or with an older one whose command line may lack
    an option this window passes. No diff in Linux also means this folder's."""
    return ('R="$1"; H="$2"; shift 2; if diff -rq -x __pycache__ "$R/src/metapool/%s" "$H/src/metapool/%s" >/dev/null 2>&1; '
            'then S="$R/src"; else S="$H/src"; fi; exec env PYTHONPATH="$S" "$R/runtime/python/launch-python" -B '
            '-m metapool.%s.cli --runtime "$R" "$@"' % (package, package, package))


def windows_path(path: Path) -> str:
    text = str(path)
    return text[4:] if text.startswith("\\\\?\\") and not text.startswith("\\\\?\\UNC\\") else text


def linux_form(path: Path) -> str:
    if native.HERE:         # a backslash is a letter like any other in a name there
        return str(path)
    from metapool.cli import linux_path
    return str(linux_path(windows_path(path))).replace("\\", "/")


def show_file(path: Path) -> None:
    """A folder in the file manager, a page in the browser."""
    if native.HERE:
        from metapool.gui.app import open_path
        open_path(path)
    else:
        os.startfile(windows_path(path))  # noqa: S606 (what the user's own programs open)


class Linux:
    """The MetaPool Linux system as the MetaPool window chose it."""

    package = ""  # the program's folder in src/metapool

    def __init__(self, project_root: Path, config: Path | None = None):
        from metapool.platform.wsl_client import load_worker_config
        self.project_root = project_root
        self.config = load_worker_config(config or project_root / "wsl-worker.json")

    @property
    def name(self) -> str:
        return native.system_name() if native.is_native(self.config["distribution"]) else self.config["distribution"]

    def argv(self, *arguments: str) -> list[str]:
        if native.is_native(self.config["distribution"]):
            # MetaPool's home holds the packages of the programs too
            return ["/usr/bin/env", "HOME=" + self.config["identity"]["home"], "PYTHONUTF8=1", "bash", "-c",
                    script(self.package), "bash", self.config["linux_root"], str(self.project_root), *arguments]
        return ["wsl.exe", "-d", self.config["distribution"], "-u", self.config["user"], "--exec", "bash", "-c",
                script(self.package), "bash", self.config["linux_root"], linux_form(self.project_root), *arguments]

    def start(self, *arguments: str) -> subprocess.Popen:
        return subprocess.Popen(self.argv("--json-progress", "--stop-on-eof", *arguments), stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NO_WINDOW,
                                start_new_session=native.HERE)  # Ctrl+C in the window's terminal is not «Stop»

    def run_json(self, *arguments: str):
        result = subprocess.run(self.argv(*arguments), capture_output=True, creationflags=NO_WINDOW, timeout=600)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.decode("utf-8", "replace").strip() or f"exit code {result.returncode}")
        return json.loads(result.stdout.decode("utf-8"))


class ProgramWindow:
    """The window in the frame that MetaPool's has too (gui/shell.py). What a subclass adds: _title(), _first_words(),
    _sections() (its pages and the buttons of the bar), _received(), _progress(), _done()."""

    name = ""               # of the program; never translated
    system = Linux

    def __init__(self, root: tk.Tk, project_root: str | Path, *, language: str | None = None, linux=None):
        self.root, self.project_root = root, Path(project_root)
        try:
            i18n.set_language(language or i18n.load_preference(self.project_root))
        except ValueError:
            pass
        theme.select(theme.saved(self.project_root))
        theme.apply(root)
        try:
            self._icons = icon.apply(root, PICTURES[self.name])
        except tk.TclError:
            self._icons = []
        start.opening_size(root)
        self.events: queue.Queue = queue.Queue()
        self.process: subprocess.Popen | None = None
        self._table: Path | None = None         # of the samples, for the command that runs
        self.status = tk.StringVar(root)        # made once: a change of the language builds the window again around it
        self._pending_language: str | None = None
        self._closed = self._failed = self._stopping = False
        self._since = 0.0
        self.linux, self.linux_error = linux, None
        if self.linux is None:
            try:
                self.linux = self.system(self.project_root)
            except (OSError, RuntimeError, ValueError) as error:     # a damaged connection file too: the window opens and says so
                self.linux_error = str(error)
        self._connected: bool | None = None if self.linux is not None else False      # None: not answered yet
        self._build()
        self._greet()
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.report_callback_exception = start.Unexpected(root, self.name, lambda text: self.say(text, failed=True))
        root.after(100, self._pump)

    # ---------------------------------------------------------------- layout
    def _title(self) -> str:
        """Of the window: the program, and what it is for."""
        raise NotImplementedError

    def _first_words(self) -> str:
        """What to do first, in the bar."""
        raise NotImplementedError

    def _sections(self) -> None:
        """Makes the pages (_page) and the buttons of the bar that the first of them offers (first_buttons)."""
        raise NotImplementedError

    def _build(self) -> None:
        self.root.title(self._title())
        self.shell = shell = Shell(self.root, self.name, self.status, project_root=self.project_root,
                                   on_language=self.change_language, on_section=self._show_state)
        shell.pack(fill="both", expand=True)
        self.tabs, self.progress, self.look_button = shell.pages, shell.progress, shell.look_button
        self.language_choice, self.language_box = shell.language_choice, shell.language_box
        self.stop_button = ttk.Button(shell.actions, text=t("Stop"), command=self.stop, style="Side.TButton")
        self.first_buttons: tuple[ttk.Button, ...] = ()
        self.idle_controls: list[ttk.Widget] = []       # grey while a command runs
        self._sections()
        self._busy(self.process is not None)
        shell.mark()

    def _page(self, text: str, picture: str, *, scrolls: bool = True) -> ttk.Frame:
        """A section of the menu; returns the frame for its blocks. ``scrolls``: False for a page whose table takes the height."""
        page = (widgets.ScrollPage(self.tabs, padding=widgets.PAGE) if scrolls else
                ttk.Frame(self.tabs, style="Page.TFrame", padding=theme.px(*widgets.PAGE)))
        self.shell.add(page, text, picture)
        return page.inside if scrolls else page

    def _greet(self) -> None:
        self.say(self._first_words() if self.linux is not None else
                 t("The MetaPool Linux runtime was not found: install and connect MetaPool first."))

    # ---------------------------------------------------------------- the bar and the line about Linux
    def say(self, text: str, *, failed: bool = False) -> None:
        """What the program is doing or has done; ``failed``: in red."""
        self.status.set(text)
        if failed != self._failed:
            self._failed = failed
            self._show_state()

    def _show_state(self) -> None:
        running = self.process is not None
        first = self.tabs.select() == self.tabs.tabs()[0]
        self.shell.offer(*((self.stop_button,) if running else self.first_buttons if first else ()),
                         running=running, failed=self._failed)
        self.shell.linux(self._connected)

    def share(self, part: float | None) -> None:
        """How far the work is, from 0 to 1; None: it does not say, and the bar moves back and forth."""
        if part is not None:
            self.progress.stop()
            self.progress.configure(mode="determinate", maximum=100, value=100 * part)
        elif str(self.progress["mode"]) != "indeterminate":
            self.progress.configure(mode="indeterminate", maximum=100, value=0)
            self.progress.start(20)

    def _tick(self) -> None:
        if self.process is not None:
            seconds = int(time.monotonic() - self._since)
            self.shell.note.set(t("time {time}", time=f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"))
            self.root.after(500, self._tick)

    # ---------------------------------------------------------------- the language
    def change_language(self) -> None:
        """Save the language for all the programs and show this window in it at once."""
        code = {name: key for key, name in i18n.LANGUAGES.items()}.get(self.language_choice.get())
        if code is None or code == i18n.language():
            return
        i18n.save_preference(self.project_root, code)
        if self.process is not None:  # the running job's rows would be lost: apply after it
            self.say(t("Language saved; the window switches to it when the work is done."))
            self._pending_language = code
            return
        self._apply_language(code)
        self._greet()

    def _apply_language(self, code: str) -> None:
        """Builds the window again: what it shows is in the lists and variables of the subclass, not in its widgets."""
        self._pending_language = None
        i18n.set_language(code)
        section = self.tabs.index(self.tabs.select())
        with smooth.held(self.root):
            self.shell.destroy()
            theme.apply(self.root)
            self._build()
            self.tabs.select(section)

    # ---------------------------------------------------------------- running
    def _run(self, arguments: list[str], message: str, *, kind: str) -> None:
        if self.process is not None:
            return
        try:
            process = self.linux.start(*arguments)
        except OSError as error:
            self._finished(kind, 1, str(error))
            return
        self.process, self._stopping = process, False
        self.say(message)
        self._since = time.monotonic()
        self._busy(True)
        self._tick()

        errors: list[bytes] = []
        other = threading.Thread(target=lambda: errors.append(process.stderr.read()), daemon=True)

        def read():
            try:
                for line in process.stdout:
                    try:
                        self.events.put(("progress", json.loads(line.decode("utf-8"))))
                    except ValueError:
                        continue
            finally:
                other.join()
                self.events.put(("finished", (kind, process.wait(), b"".join(errors).decode("utf-8", "replace").strip())))
        # both at once: a command that has more to say on the one than a pipe holds would wait for good
        other.start()
        threading.Thread(target=read, daemon=True).start()

    def _busy(self, busy: bool) -> None:
        """The controls while a command runs, and after it."""
        for control in (*self.first_buttons, *self.idle_controls):
            control.state(["disabled" if busy else "!disabled"])
        self.stop_button.state(["!disabled" if busy else "disabled"])
        self.share(None if busy else 0)
        self._show_state()

    def _ask(self, kind: str, *arguments: str) -> None:
        """A quick question to the command line; its answer comes to _received(kind, …)."""
        def work():
            try:
                answer = self.linux.run_json(*arguments)
            except BaseException:
                self.events.put(("linux", self._connected or False))
                raise
            self.events.put(("linux", True))
            return answer
        self._later(kind, work)

    def _later(self, kind: str, work: Callable) -> None:
        """Work beside the window; what it returns comes to _received(kind, …)."""
        def run():
            try:
                self.events.put((kind, work()))
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
                self.events.put(("error", str(error)))
        threading.Thread(target=run, daemon=True).start()

    def stop(self) -> None:
        if self.process is not None and self.process.stdin is not None:
            self._stopping = True
            self.say(t("Stopping…"))
            try:
                self.process.stdin.close()
            except OSError:
                pass

    def _pump(self) -> None:
        # armed before the events are handled. One that failed ended the polling for good: the window
        # stayed at «cleaning…» whatever came after
        self.root.after(100, self._pump)
        if start.asked_to_show(self.project_root, self.name):
            smooth.front(self.root)
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == "linux":
                    self._connected = value
                    self._show_state()
                elif kind == "error":
                    self.say(i18n.runtime(value), failed=True)
                elif kind == "progress":
                    self._progress(value)
                elif kind == "finished":
                    self._finished(*value)
                else:
                    self._received(kind, value)
        except queue.Empty:
            pass

    def _received(self, kind: str, value) -> None:
        """The answer to _ask() or _later()."""

    def _progress(self, event: dict) -> None:
        """A line of the command (--json-progress)."""

    def _done(self, kind: str, code: int, reason: str) -> None:
        """The command ended; `reason` is what it said last when it failed."""

    def _finished(self, kind: str, code: int, errors: str) -> None:
        self.process = None
        if self._pending_language:
            self._apply_language(self._pending_language)
        self._busy(False)
        said = errors.splitlines()[-1] if errors else t("Exit code {code}", code=code)
        self._done(kind, code, said.removeprefix(self.name + ": ") if code else "")

    def not_done(self, reason: str) -> None:
        """What a command that did not end well leaves in the bar; one that the user stopped has not failed."""
        self.say(t("Not done: {reason}", reason=reason), failed=not self._stopping)

    def open_folder(self, folder: Path) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        show_file(folder)

    def _drop_table(self) -> None:
        if self._table is not None:
            self._table.unlink(missing_ok=True)
            self._table = None

    def close(self) -> None:
        if self.process is not None:
            if not messagebox.askyesno(self.name, t("Work is running. Stop it and close {program}?", program=self.name),
                                       parent=self.root):
                return
            self.stop()
        self._closed = True
        self._drop_table()          # nothing hears the end of the command any more
        self.root.destroy()


def start_language(project_root: str | Path) -> str:
    """The language MetaPool's window shows when it opens the program, else the saved one."""
    code = os.environ.get("METAPOOL_LANGUAGE", "")
    return code if code in i18n.LANGUAGES else i18n.load_preference(project_root)


def open_window(window: type[ProgramWindow], project_root: str | Path) -> int:
    folder = io_path(project_root).resolve()
    return start.run(folder, lambda root: window(root, folder, language=start_language(folder)), window.name)
