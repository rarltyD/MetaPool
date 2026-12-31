"""How a program's window starts, shows an error and closes (gui/start.py), and MetaPool's hints about memory and method."""
import os
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import no_boxes  # noqa: F401  (a message box nobody expects fails the test)
import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)
from metapool.gui import app as gui, shell, start
from metapool.platform import native
from metapool.runtime.jobs import JobController

SRC = str(Path(gui.__file__).resolve().parents[2])


class VersionTests(unittest.TestCase):
    def test_letter_releases_show_a_letter_and_sort_after_the_base(self):
        self.assertEqual(gui.display_version("1.2.3"), "1.2.3")
        self.assertEqual(gui.display_version("1.2.3.1"), "1.2.3a")
        self.assertEqual(gui.display_version("1.2.3.2"), "1.2.3b")
        self.assertEqual(gui.display_version("1.3.0"), "1.3.0")
        self.assertEqual(gui.display_version("1.3.0b1"), "1.3.0-beta")
        self.assertEqual(gui.display_version("1.3.0b2"), "1.3.0-beta.2")
        self.assertEqual(gui.display_version("1.3.0rc1"), "1.3.0rc1")
        key = lambda value: tuple(int(part) for part in value.split("."))
        self.assertLess(key("1.2.3"), key("1.2.3.1"))
        self.assertLess(key("1.2.3.1"), key("1.3.0"))


class NameTests(unittest.TestCase):
    def test_a_name_is_the_same_in_every_language(self):
        self.assertEqual({name: "".join(word for word, _colour in parts) for name, parts in shell.BRANDS.items()},
                         {name: name for name in ("MetaPool", "MetaCleaner", "MetaGenus")})


class CommandTests(unittest.TestCase):
    """What opens a program's window: the way this one was started; a release goes through the check of its folder."""

    def test_from_the_sources(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(sys, "argv", ["C:/x/metapool/__main__.py"]):
            self.assertEqual(start.command(Path(folder))[-2:], ["-m", "metapool"])
            for program in ("MetaCleaner", "MetaGenus"):
                self.assertEqual(start.command(Path(folder), program)[-1], str(Path(folder) / f"{program}.pyw"))

    def test_from_a_release(self):
        with tempfile.TemporaryDirectory() as folder:
            scripts = Path(folder) / "scripts"
            scripts.mkdir()
            for program in shell.BRANDS:
                (scripts / f"{program}.pyw").touch()
            with patch.object(sys, "argv", [str(scripts / "MetaPool.pyw"), "--launch"]):
                for program in shell.BRANDS:        # the release for Linux itself has no such check
                    self.assertEqual(start.command(Path(folder), program)[-1], str(scripts / f"{program}.pyw"))
                (scripts / "portable_bootstrap.py").touch()
                check = [str(scripts / "portable_bootstrap.py"), "--launch"]
                self.assertEqual(start.command(Path(folder))[-2:], check)
                self.assertEqual(start.command(Path(folder), "MetaGenus")[-4:], [*check, "--app", "MetaGenus"])

    def test_a_program_opens_in_this_window_s_language(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(start.subprocess, "Popen") as popen, \
                patch.object(start.i18n, "language", return_value="ja"):
            for another in (False, True):
                start.open_program(Path(folder), "MetaGenus", another=another)
                environment = popen.call_args.kwargs["env"]
                self.assertEqual(environment["METAPOOL_LANGUAGE"], "ja")
                self.assertEqual(environment.get(start.NEW_WINDOW_ENV), "1" if another else None)


class UnexpectedTests(unittest.TestCase):
    """An error that nobody foresaw had a box at every beat of a timer, back as soon as it was closed."""

    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display unavailable: {error}")
        self.addCleanup(self.root.destroy)
        self.root.withdraw()
        self.said, self.boxes = [], []
        self.root.report_callback_exception = start.Unexpected(self.root, "MetaPool", self.said.append)

    def beat(self, times):
        """A timer that fails every time."""
        def fail():
            if len(self.said) < times - 1:
                self.root.after(1, fail)
            raise KeyError("size_bytes")
        self.root.after(1, fail)
        until = time.monotonic() + 20
        while len(self.said) < times and time.monotonic() < until:
            self.root.update()
        self.assertEqual(len(self.said), times)

    def test_the_same_error_has_one_box_and_a_short_log(self):
        with patch.object(start.messagebox, "showerror", side_effect=lambda title, text, **_: self.boxes.append((title, text))), \
                self.assertLogs("metapool.gui", "ERROR") as log:
            self.beat(20)
            self.assertEqual(len(log.output), 5)        # the 1st, 2nd, 4th, 8th and 16th
            self.assertIn("Traceback", log.output[0])
            self.root.after(1, lambda: int("x"))        # another one has a box of its own
            self.root.after(5)
            self.root.update()
        self.assertEqual([title for title, _ in self.boxes], ["MetaPool"] * 2)
        self.assertIn("Unexpected error: KeyError: 'size_bytes'", self.boxes[0][1])
        self.assertTrue(self.boxes[1][1].startswith("invalid literal"), self.boxes[1])      # it says itself what is wrong
        self.assertEqual(self.said[-1], self.boxes[1][1].splitlines()[0])

    def test_no_box_above_an_open_one(self):
        def waits(title, text, **_):        # as Windows' own: the timers go on under it
            self.boxes.append(text)
            self.root.after(1, lambda: {}["another place"])
            for _ in range(20):
                self.root.after(1)
                self.root.update()
        with patch.object(start.messagebox, "showerror", side_effect=waits), self.assertLogs("metapool.gui", "ERROR"):
            self.root.after(1, lambda: [][0])
            self.root.after(5)
            self.root.update()
        self.assertEqual(len(self.boxes), 1)
        self.assertEqual(len(self.said), 2)


def window_lock_taken(folder: str, program: str = "MetaPool") -> bool:
    """Whether a window holds the lock of this folder. OpenMutexW never creates the mutex: CreateMutexW
    (start.instance_lock) would take it first and turn the window away."""
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenMutexW.restype = wintypes.HANDLE
    kernel32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    synchronize = 0x00100000
    handle = kernel32.OpenMutexW(synchronize, False, start.instance_lock_name(gui.io_path(folder).resolve(), program))
    if handle:
        kernel32.CloseHandle(handle)
    return bool(handle)


@unittest.skipUnless(os.name == "nt", "named mutex is Windows-only")
class OneWindowTests(unittest.TestCase):
    def test_the_lock_is_of_one_program_in_one_folder_until_it_is_released(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            handle, already = start.instance_lock(Path(first))
            self.assertFalse(already)
            for folder, program, taken in ((first, "MetaPool", True), (second, "MetaPool", False), (first, "MetaGenus", False)):
                other, already = start.instance_lock(Path(folder), program)
                self.assertEqual(already, taken, (folder, program))
                start.release_lock(other)
            start.release_lock(handle)
            self.assertFalse(window_lock_taken(first))

    def test_a_second_start_shows_the_open_window_and_exits(self):
        # The bundled Python ignores PYTHONPATH (._pth file): put src on the path.
        code = ("import sys; sys.path.insert(0, sys.argv[2]); from importlib import import_module; "
                "sys.exit(import_module(sys.argv[3]).main(sys.argv[1]))")
        env = {name: value for name, value in os.environ.items() if name != start.NEW_WINDOW_ENV}
        windows = {"MetaPool": "metapool.gui.app", "MetaCleaner": "metapool.cleaner.gui", "MetaGenus": "metapool.genus.gui"}
        with tempfile.TemporaryDirectory() as folder:
            begin = lambda module: [sys.executable, "-B", "-c", code, folder, SRC, module]  # noqa: E731
            first = {program: subprocess.Popen(begin(module), env=env) for program, module in windows.items()}
            try:
                for program, module in windows.items():
                    with self.subTest(program=program):
                        window, activate = first[program], start.activation_file(Path(folder), program)
                        # The first window starts and takes the lock: waited for, not timed (a slow CI runner)
                        deadline = time.monotonic() + 120
                        while not window_lock_taken(folder, program) and window.poll() is None and time.monotonic() < deadline:
                            time.sleep(0.1)
                        self.assertIsNone(window.poll(), "the first window must start")
                        self.assertTrue(window_lock_taken(folder, program), "the first window must take the lock")
                        second = subprocess.run(begin(module), env=env, timeout=60)
                        self.assertEqual(second.returncode, 0)
                        self.assertIsNone(window.poll(), "the first window must stay open")
                        # The open window takes the request within its 0.1 s poll, once its own start is done.
                        deadline = time.monotonic() + 120
                        while activate.exists() and time.monotonic() < deadline:
                            time.sleep(0.1)
                        self.assertFalse(activate.exists())
            finally:
                for window in first.values():
                    window.kill()
                    window.wait(10)

    def test_a_start_beside_a_window_that_closes_just_then_opens_one(self):
        """It asked the window that was going to show itself, and nobody was there to do it."""
        with tempfile.TemporaryDirectory() as name:
            folder, taken = Path(name), start.instance_lock
            going = taken(folder)[0]
            answers = []

            def lock(*of):
                handle, open_already = taken(*of)
                answers.append(open_already)
                if len(answers) == 1:           # here the other window ends: after this look and before the request
                    start.release_lock(going)
                return handle, open_already
            shown = []
            with patch.object(start, "instance_lock", lock):
                self.assertEqual(start.run(folder, lambda root: (shown.append(True), root.after(1, root.destroy))), 0)
            self.assertEqual((answers, shown), ([True, False], [True]))
            self.assertFalse(start.activation_file(folder).exists())
            self.assertFalse(window_lock_taken(name))

    def test_a_window_asked_for_when_it_was_gone_opens_again(self):
        def closed(root):
            root.after(1, root.destroy)
            start.ask_open_window_to_show(folder, "MetaGenus")      # nobody looks at it any more
        with tempfile.TemporaryDirectory() as name, patch.object(start.subprocess, "Popen") as popen:
            folder = Path(name)
            self.assertEqual(start.run(folder, closed, "MetaGenus"), 0)
            self.assertEqual(popen.call_args.args[0], start.command(folder, "MetaGenus"))
            self.assertFalse(window_lock_taken(name, "MetaGenus"))
            popen.reset_mock()
            self.assertEqual(start.run(folder, lambda root: root.after(1, root.destroy), "MetaGenus"), 0)
            popen.assert_not_called()


class UnreadableResultTests(unittest.TestCase):
    def test_an_open_result_that_cannot_be_read_any_more_says_why(self):
        # a turn kept only in its saved folder names that folder; it does not send the user to «Resume»
        from metapool.platform.wsl_client import MOVED_COPY_MESSAGE
        moved = MOVED_COPY_MESSAGE.format(folder="D:\\out\\MetaPool_run-1",
                                          reason="The saved folder is missing: D:\\out\\MetaPool_run-1")
        with tempfile.TemporaryDirectory() as folder:
            root = tk.Tk()
            root.withdraw()
            try:
                window = gui.MetaPoolApp(root, folder, controller=JobController(Path(folder) / "jobs"), language="en")
                for error, shown in ((moved, moved), (None, "The local copy of the result is unavailable. Select "
                                                            "the job and press “Resume” to fetch it again from Linux.")):
                    with self.subTest(error=bool(error)):
                        record = {"run_id": "run-1", "state": "failed" if error else "completed", "error": error,
                                  "result_available_locally": False, "can_resume": False}
                        window.controller = window._wsl_controller = SimpleNamespace(cached_runs=[record])
                        window._report, window._view_result = {"run_id": "run-1"}, Path(folder) / "x.tsv"
                        window.refresh_history()
                        self.assertEqual(window.result_info.get(), shown)
                        self.assertIsNone(window._view_result)
            finally:
                root.destroy()


class ReviewTests(unittest.TestCase):
    """Small findings of the full review."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display unavailable: {error}")
        self.addCleanup(self.root.destroy)
        self.root.withdraw()
        self.folder = Path(folder.name)
        self.app = gui.MetaPoolApp(self.root, folder.name, controller=JobController(self.folder / "jobs"), language="en")

    def test_an_error_after_a_stopped_analysis_has_its_box(self):
        app = self.app
        app.refresh_history = lambda: None
        app._history, app._run_id = {"run-1": {"run_id": "run-1", "state": "cancelled"}}, "run-1"
        for stopping, boxes in ((True, 0), (False, 1)):
            with self.subTest(stopping=stopping), patch.object(gui.messagebox, "showerror") as box:
                (app._stop_requested.set if stopping else app._stop_requested.clear)()
                app._handle_event("error", RuntimeError("the drive is gone"))
                self.assertEqual(box.call_count, boxes)
                self.assertEqual(app._failed, not stopping)
                self.assertIn("the drive is gone", app.status.get())

    def test_a_folder_that_could_not_be_saved_is_not_called_saved(self):
        app = self.app
        app.refresh_history = lambda: None
        with patch.object(gui.messagebox, "showerror") as box:
            app._handle_event("save_failed", "no room")
            app._handle_event("completed", None)
        self.assertEqual(box.call_count, 1)
        self.assertIn("Save the results folder with", app.status.get())
        app._handle_event("completed", None)
        self.assertIn("the result is saved", app.status.get())

    def test_a_memory_limit_that_is_no_number_of_gib(self):
        app = self.app
        app._wsl_controller = app.controller = SimpleNamespace(_hello={"memory_total_mb": 64 * 1024})
        app._wsl_catalog = {"databases": {"/db/x": {"part_memory_mb": 5530, "parts": [{}] * 3}}}
        app.database.set("/db/x")
        for text in ("nan", "inf", "-inf", "", "a lot"):
            with self.subTest(text=text):
                app.ram_gb.set(text)
                app._describe_memory()
                self.assertIn("At least one database part", app.memory_hint.get())
        app.ram_gb.set("0,5")
        app._describe_memory()
        self.assertIn("Too low", app.memory_hint.get())

    def test_a_quoted_path_of_explorer_is_measured_too(self):
        self.parts_are_advised(64)

    def test_a_small_pc_is_told_the_number_of_parts_too(self):
        """Where Linux has 8 GiB or less (WSL on a PC of 16 GB) «Choose the FASTA» stood there after it was chosen."""
        self.parts_are_advised(7.4)

    def parts_are_advised(self, memory_gb):
        app = self.app
        app._wsl_controller = app.controller = SimpleNamespace(_hello={"memory_total_mb": int(memory_gb * 1024)},
                                                               supports_database_build=True, pinned_builds={})
        app._wsl_catalog = {"databases": {}}
        fasta = self.folder / "my proteins.faa"
        fasta.write_bytes(b">a_1\n" + b"ACDE" * 1000 + b"\n")
        app._build_database_dialog()
        form = app._database_build_form
        try:
            words = lambda: [child.cget("text") for child in form["dialog"].winfo_children()[0].winfo_children()  # noqa: E731
                             if child.winfo_class() == "TLabel"]
            self.assertTrue(any("Choose the FASTA" in text for text in words()))
            form["variables"]["prepared_fasta"].set(f'"{fasta}"')
            self.root.update()
            self.assertTrue(any("Recommended parts: 1" in text for text in words()), words())
        finally:
            form["dialog"].destroy()

    def test_a_wrong_number_for_a_build_is_said_in_words(self):
        """Python's own «invalid literal for int()» was shown, in English in every language."""
        app, told = self.app, []
        app._wsl_controller = app.controller = SimpleNamespace(_hello={"memory_total_mb": 8192},
                                                               supports_database_build=True, pinned_builds={})
        app._wsl_catalog = {"databases": {}}
        app._build_database_dialog()
        form = app._database_build_form
        for name in ("prepared_fasta", "nodes"):
            form["variables"][name].set(str(self.folder / name))
        try:
            with patch("metapool.gui.app.messagebox.showerror", lambda title, text, **_: told.append(text)), \
                    patch.object(app, "_begin_database_build") as begun:
                for parts, threads, ram, words in (("", "4", "4", "a number of parts from 1 to 256"),
                                                   ("2.5", "4", "4", "a number of parts from 1 to 256"),
                                                   ("2", "all", "4", "“CPU threads”: enter a whole number"),
                                                   ("2", "0", "4", "“CPU threads”: the number must be at least 1"),
                                                   ("2", "4", "much", "“Kaiju memory limit”: enter a number"),
                                                   ("2", "4", "4000", "“Kaiju memory limit”: allowed range")):
                    form["variables"]["part_count"].set(parts)
                    app.threads.set(threads)
                    app.ram_gb.set(ram)
                    form["button"].invoke()
                    self.assertIn(words, told[-1])
                self.assertEqual((len(told), begun.call_count), (6, 0))
                app.ram_gb.set("4")
                form["button"].invoke()
                self.assertEqual((len(told), begun.call_args.args[0]["part_count"], begun.call_args.args[0]["threads"],
                                  begun.call_args.args[0]["memory_budget_mb"]), (6, 2, 4, 4096))
        finally:
            form["dialog"].destroy()

    def test_another_linux_version_waits_until_the_current_action_ends(self):
        """Chosen while an analysis ran, the dialog closed and nothing was connected, without a word."""
        app, connected = self.app, []
        choices = [{"path": self.folder / "old.json", "config": {"distribution": "MetaPool-Test", "linux_root": "/home/metapool/metapool-wsl-runtime-v1"}}]

        def parts(widget):
            for child in widget.winfo_children():
                yield child
                yield from parts(child)
        with patch("metapool.platform.wsl_installation.list_worker_configs", return_value=choices), \
                patch.object(app, "connect_wsl", lambda path, persist: connected.append((path, persist))):
            app._choose_worker_version()
            dialog = next(child for child in self.root.winfo_children() if isinstance(child, tk.Toplevel))
            tree = next(part for part in parts(dialog) if part.winfo_class() == "Treeview")
            connect = next(part for part in parts(dialog) if part.winfo_class() == "TButton")
            tree.selection_set("0")
            app._worker = SimpleNamespace(is_alive=lambda: True)
            with patch.object(gui.messagebox, "showinfo") as told:
                connect.invoke()
            self.assertIn("Wait until the current action ends.", told.call_args.args)
            self.assertEqual((connected, bool(dialog.winfo_exists())), ([], True))
            app._worker = None
            connect.invoke()
        self.assertEqual((connected, bool(dialog.winfo_exists())), ([(self.folder / "old.json", True)], False))


class ClosingTests(unittest.TestCase):
    """The window goes at once and Linux is left behind it; another start meanwhile keeps the window."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display unavailable: {error}")
        self.app = gui.MetaPoolApp(self.root, folder.name, controller=JobController(self.folder / "jobs"), language="en")
        self.addCleanup(lambda: self.app._closed or self.root.destroy())
        self.go_on = threading.Event()
        self.addCleanup(self.go_on.set)
        self.root.update()

    def until(self, done):
        limit = time.monotonic() + 20
        while not done() and time.monotonic() < limit:
            self.root.update()
            time.sleep(0.005)
        self.assertTrue(done())

    def connecting(self):
        """Linux is being started until ``go_on``, and then it does not answer."""
        def action():
            self.go_on.wait(20)
            raise RuntimeError("no Linux")
        self.app._background(action, "wsl_connected", scope="connect")

    def test_the_form_can_be_filled_while_linux_is_being_connected(self):
        self.app.mode.set("Greedy")             # with MEM its settings are grey
        self.connecting()
        self.assertEqual(self.app.backend_state.get(), "Connecting to Linux…")
        self.assertTrue(all(control.instate(["!disabled"]) for control in self.app.form_controls))
        self.assertTrue(self.app.start_button.instate(["disabled"]) and self.app.check_button.instate(["disabled"]))
        self.assertFalse(self.app.progress.winfo_ismapped())
        with patch.object(gui.messagebox, "showerror") as box:
            self.go_on.set()
            self.until(lambda: not self.app._busy)
        self.assertIn("no Linux", box.call_args.args[1])
        self.assertEqual(self.app.backend_state.get(), "Linux is not connected")

    def test_closed_while_linux_is_being_connected(self):
        self.connecting()
        self.app.close()                                    # nothing is lost: nothing is asked
        self.assertEqual((self.root.state(), self.app._closed), ("withdrawn", False))
        self.go_on.set()
        self.until(lambda: self.app._closed)

    def test_what_has_ended_is_at_work_until_its_last_event_is_handled(self):
        """Something begun between the two had its buttons unlocked by the end of what came before it."""
        app = self.app
        app.root.after_cancel(app._poll_id)
        app._background(lambda: None, "check")
        app._worker.join(20)
        self.assertTrue(app.busy)
        began = []
        app._background(lambda: began.append(1), "check")
        self.assertEqual(began, [])
        app._poll()
        self.assertFalse(app.busy)

    def test_a_stop_while_the_window_shows_that_it_has_begun_is_kept(self):
        """Painting the buttons lets a click in, and what it had asked for was forgotten as the work began."""
        app, seen = self.app, []
        painted = app._set_busy

        def busy(value, **options):
            painted(value, **options)
            if value:
                app.cancel()
        with patch.object(app, "_set_busy", busy):
            app._background(lambda: seen.append(app._stop_requested.is_set()), "check", cancellable=True)
            self.until(lambda: not app.busy)
        self.assertEqual(seen, [True])

    def test_a_failure_while_it_closes_is_said_before_the_window_goes(self):
        def action():
            self.go_on.wait(20)
            raise OSError(28, "No space left on device")
        self.app._background(action, "export")
        with patch.object(gui.messagebox, "askyesno", return_value=True), patch.object(gui.messagebox, "showerror") as box:
            self.app.close()
            self.go_on.set()
            self.until(lambda: self.app._closed)
        self.assertIn("No space left on device", box.call_args.args[1])

    def test_a_chosen_linux_is_the_next_start_s_only_once_this_window_has_it(self):
        """Written down before the Linux in use was left, the choice stood although the window had not followed it."""
        app, order, actions = self.app, [], []
        chosen = self.folder / "other.json"
        chosen.write_text("{}", encoding="utf-8")
        client = SimpleNamespace(catalog=lambda: order.append("asked"), refresh_runs=lambda: None, clear_unfinished=lambda: None,
                                 close=lambda: order.append("given up"))

        def refuses():
            raise OSError("still at work")
        with patch.object(app, "_background", lambda action, kind, **_: actions.append(action)), \
                patch("metapool.platform.wsl_client.load_worker_config", return_value={}), \
                patch("metapool.platform.wsl_client.WslJobController", return_value=client), \
                patch("metapool.platform.wsl_installation.activate_worker_config", lambda *_: order.append("kept")):
            app.connect_wsl(chosen, persist=True)
            before = app._worker_config_path
            app._wsl_controller = SimpleNamespace(config=None, close=refuses)
            with self.assertRaisesRegex(OSError, "still at work"):
                actions[0]()
            self.assertEqual((order, app._worker_config_path), (["asked", "given up"], before))
            app._wsl_controller = SimpleNamespace(config=None, close=lambda: order.append("left"))
            actions[0]()
        self.assertEqual((order[2:], app._worker_config_path), (["asked", "left", "kept"], gui.io_path(chosen)))
        app._wsl_controller = None

    def test_asked_for_again_while_linux_is_being_left(self):
        self.app._wsl_controller = SimpleNamespace(close=lambda: self.go_on.wait(20))
        self.app.close()
        self.assertEqual((self.root.state(), self.app._closed), ("withdrawn", False))
        start.ask_open_window_to_show(self.folder)
        self.until(lambda: self.root.state() == "normal")
        with patch.object(self.app, "connect_wsl") as connect:
            self.go_on.set()
            self.until(lambda: connect.called)
        self.assertEqual((self.app._closed, self.app._closing), (False, False))
        self.app.close()                                    # and it can be closed as ever
        self.until(lambda: self.app._closed)


class ReadyTests(unittest.TestCase):
    def test_another_start_shows_the_window_and_the_menu_follows_the_pages(self):
        with tempfile.TemporaryDirectory() as folder:
            root = tk.Tk()
            root.withdraw()
            try:
                window = gui.MetaPoolApp(root, folder, controller=JobController(Path(folder) / "jobs"))
                shown = []
                window._show_window = lambda: shown.append(True)
                start.ask_open_window_to_show(Path(folder))
                window._poll()
                window._poll()
                self.assertEqual(shown, [True])
                self.assertFalse(start.activation_file(Path(folder)).exists())
                # The section buttons follow the pages, also when code switches them.
                window.tabs.select(window.setup_tab)
                root.update()
                self.assertEqual(str(window._nav_buttons[str(window.setup_tab)].cget("style")), "NavOn.TButton")
                self.assertEqual(str(window._nav_buttons[window.tabs.tabs()[0]].cget("style")), "Nav.TButton")
            finally:
                root.destroy()

    def test_greedy_memory_hint_and_refusal_on_nr_euk_sizes(self):
        from metapool.gui import i18n
        i18n.set_language("en")
        with tempfile.TemporaryDirectory() as folder:
            root = tk.Tk()
            root.withdraw()
            try:
                window = gui.MetaPoolApp(root, folder, controller=JobController(Path(folder) / "jobs"), language="en")
                fake = SimpleNamespace(_hello={"memory_total_mb": 128 * 1024})
                window._wsl_controller = window.controller = fake
                window._wsl_catalog = {"databases": {"/db/nr_euk_2023": {
                    "part_memory_mb": 5530, "all_parts_memory_mb": 215000, "parts": [{}] * 47}}}
                window.database.set("/db/nr_euk_2023")
                window.mode.set("Greedy")
                window.ram_gb.set("230")
                for on_linux, words in ((False, "Linux has 128 GiB"), (True, "this computer has 128 GiB")):
                    with patch.object(native, "HERE", on_linux):
                        window._describe_memory()
                    self.assertIn(words, window.memory_hint.get())
                fake._hello["memory_total_mb"] = 240 * 1024
                window.ram_gb.set("64")
                window._describe_memory()
                self.assertIn("Too low for Greedy: all 47 parts", window.memory_hint.get())
                window.ram_gb.set("220")
                window._describe_memory()
                self.assertIn("Greedy keeps all 47 parts", window.memory_hint.get())
                window.mode.set("MEM")
                window.ram_gb.set("64")
                window.threads.set("15")
                window._describe_memory()
                self.assertIn("MEM searches 10 of 47 parts", window.memory_hint.get())
                self.assertNotIn("The limit is above", window.memory_hint.get())
                # a limit above what Linux has never trips; the hint says so.
                window.ram_gb.set("250")
                for on_linux, words in ((False, "The limit is above the memory of Linux (240 GiB)"),
                                        (True, "The limit is above this computer's memory (240 GiB)")):
                    with patch.object(native, "HERE", on_linux):
                        window._describe_memory()
                    self.assertIn("MEM searches", window.memory_hint.get())
                    self.assertIn(words, window.memory_hint.get())
                fake._hello["memory_total_mb"] = 128 * 1024
                window.mode.set("Greedy")
                window.ram_gb.set("230")
                window._describe_memory()  # the Greedy hint already names the Linux memory: said once
                self.assertNotIn("The limit is above", window.memory_hint.get())
            finally:
                root.destroy()

    def test_method_is_chosen_with_the_database_and_mem_greys_greedy_settings(self):
        # «Analysis method» on the database tab; an unsuitable database is refused
        # with the reason; MEM greys out the settings only Greedy reads.
        from metapool.gui import i18n
        i18n.set_language("ru")
        with tempfile.TemporaryDirectory() as folder:
            root = tk.Tk()
            root.withdraw()
            try:
                window = gui.MetaPoolApp(root, folder, controller=JobController(Path(folder) / "jobs"), language="ru")
                fake = SimpleNamespace(_hello={"memory_total_mb": 64 * 1024}, pinned_builds={}, supports_database_build=False)
                window._wsl_controller = window.controller = fake
                window._wsl_catalog = {"engines": {}, "databases": {
                    "/db/six": {"db_id": "six", "parts": [{}] * 6, "methods": {"methods": ["parts"], "proteins": "13bit"}},
                    "/db/one": {"db_id": "one", "parts": [{}], "methods": {"methods": ["whole"], "proteins": "plain"}}}}
                self.assertEqual(window.method.get(), "По частям (MetaPool)")
                window.database.set("/db/one")
                window._describe_database()
                self.assertIn("не для метода «По частям (MetaPool)»: в ней одна часть", window.database_info.get())
                self.assertIn("Выберите метод «Целый индекс (Kaiju)»", window.database_info.get())
                self.assertIn("белки в прежнем формате", window.database_info.get())
                self.assertIsNotNone(window._method_mismatch(window._wsl_catalog["databases"]["/db/one"]))
                window.method.set("Целый индекс (Kaiju)")
                self.assertIsNone(window._method_mismatch(window._wsl_catalog["databases"]["/db/one"]))
                self.assertIn("в ней 6 частей", window._method_mismatch(window._wsl_catalog["databases"]["/db/six"]))
                # MEM: -s, -e, -E grey; Greedy: all open; a run in progress keeps them all closed
                window.mode.set("MEM")
                controls = window._setting_controls
                self.assertTrue(all(controls[name].instate(["disabled"]) for name in gui.GREEDY_ONLY))
                self.assertFalse(controls["min_length"].instate(["disabled"]))
                window.mode.set("Greedy")
                self.assertFalse(any(controls[name].instate(["disabled"]) for name in gui.GREEDY_ONLY))
                window.mode.set("MEM")
                window._set_busy(True)
                window._set_busy(False)
                self.assertTrue(all(controls[name].instate(["disabled"]) for name in gui.GREEDY_ONLY))
            finally:
                root.destroy()


if __name__ == "__main__":
    unittest.main()
