"""«Trim…» with an invented Linux: what the dialog asks for, shows and refuses, and what it does to the list of samples. The command
itself: test_trim.py; the real one: tests/runtime/check_trim.py."""
import io
import json
from pathlib import Path
import queue
import tempfile
import time
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest import mock

import no_boxes  # noqa: F401  (a message box nobody expects fails the test)
import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)
from metapool.gui import app as gui, i18n, trim_window
from metapool.runtime.jobs import JobController


class Process:
    """A command that says `events` and ends with `code`; with hold=True it goes on until its input is closed, says `last` then."""

    def __init__(self, *events, code=0, errors="", hold=False, last=()):
        self.lines, self.code, self.ended = queue.Queue(), code, not hold
        self.stderr = io.BytesIO(errors.encode("utf-8"))
        for event in events:
            self.say(event)
        self.stdin = mock.Mock()
        self.stdin.close.side_effect = lambda: self.end(*last)
        if not hold:
            self.lines.put(None)
        self.stdout = iter(self.lines.get, None)

    def say(self, event):
        self.lines.put(json.dumps(event).encode("utf-8") + b"\n")

    def end(self, *events):
        for event in events:
            self.say(event)
        self.ended = True
        self.lines.put(None)

    def poll(self):
        return self.code if self.ended else None

    def wait(self, timeout=None):
        return self.code


class Linux:
    def __init__(self):
        self.started, self.next, self.tables = [], [], []

    def start(self, *arguments):
        self.started.append(list(arguments))
        self.tables.append(Path(arguments[arguments.index("--samples") + 1]).read_text(encoding="utf-8-sig"))
        return self.next.pop(0)

    def told(self, option):
        return self.started[-1][self.started[-1].index(option) + 1]


def done(number, label, records, kept, adapters="truseq", total=2):
    return {"event": "sample_done", "number": number, "total": total, "label": label, "records": records, "kept": kept, "paired": True, "adapters": adapters, "left_out": {}}


def outputs(*names):
    return {"event": "done", "folder": "/mnt/c/new", "left_out": 5, "samples": [
        {"label": name, "records": 1, "kept": 1, "paired": True, "outputs": [{"file": f"{name}_R{mate}.trimmed.fq.gz"} for mate in (1, 2)]} for name in names]}


class TrimWindowTests(unittest.TestCase):
    def setUp(self):
        i18n.set_language("en")
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()       # as the window names it: GitHub's machine has a short 8.3 name here
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display unavailable: {error}")
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.app = gui.MetaPoolApp(self.root, self.folder, controller=JobController(self.folder / "jobs"), language="en")
        self.linux, self.boxes, self.cancelled = Linux(), [], []
        for owner, name, value in ((trim_window, "Linux", lambda root, config: self.linux), (trim_window.program, "linux_form", str),
                                   (gui.messagebox, "showinfo", lambda title, text, **_: self.boxes.append(text))):
            patched = mock.patch.object(owner, name, value)
            patched.start()
            self.addCleanup(patched.stop)
        fake = SimpleNamespace(cached_runs=[], supports_database_build=True, supports_greedy_replay=True, config={"distribution": "Test", "linux_root": "/home/metapool/metapool-wsl-runtime-v19"},
                               cancel=lambda: self.cancelled.append(True))
        self.app.controller = self.app._wsl_controller = fake
        self.files = [(str(self.folder / f"{name}_R1.fastq.gz"), str(self.folder / f"{name}_R2.fastq.gz")) for name in ("Bee", "Wasp")]

    def open(self, samples=None) -> trim_window.TrimWindow:
        self.app._set_samples(self.files if samples is None else samples)
        self.app._trim = None
        self.app.open_trim()
        return self.app._trim

    def settle(self, until=lambda: False):
        for _ in range(500):
            self.app._poll()
            self.root.update()
            if until() or not self.app.busy and self.app.events.empty() and (self.app._worker is None or not self.app._worker.is_alive()):
                return
            time.sleep(0.01)
        self.fail("the work of the window did not end")

    def rows(self, window):
        return [window.tree.item(place, "values") for place in window.tree.get_children()]

    def test_the_trimmed_files_take_the_places_of_the_samples(self):
        self.app._sample_labels[self.files[1][0]] = "The wasp"
        self.app._set_samples(self.files)
        window = self.open()
        self.assertEqual([row[0] for row in self.rows(window)], ["Bee", "The wasp"])
        self.assertEqual(window.parent.get(), str(self.folder / "MetaPool-trimmed"))
        self.linux.next.append(Process({"event": "sample", "number": 1, "total": 2, "label": "Bee"}, done(1, "Bee", 1000, 990), {"event": "sample", "number": 2, "total": 2, "label": "The wasp"},
                                       done(2, "The wasp", 3000, 1500, ""), outputs("Bee", "The wasp")))
        self.app.threads.set("6")
        window.start()
        self.assertTrue(self.app.busy)
        self.settle()
        self.assertEqual(self.linux.tables, [f"Bee\t{self.files[0][0]}\t{self.files[0][1]}\nThe wasp\t{self.files[1][0]}\t{self.files[1][1]}\n"])
        self.assertEqual([self.linux.told(option) for option in ("--adapters", "--tail-quality", "--shortest", "--threads", "--language")], ["auto", "20", "33", "6", "en"])
        self.assertEqual(Path(self.linux.told("--out")), window.folder)
        self.assertRegex(window.folder.name, r"^trimmed_\d{8}-\d{6}$")
        self.assertEqual(self.rows(window), [("Bee", "1,000", "990", "99.0%", "Illumina TruSeq", "trimmed"), ("The wasp", "3,000", "1,500", "50.0%", "by the overlap of pairs", "trimmed")])
        new = [(str(window.folder / f"{name}_R1.trimmed.fq.gz"), str(window.folder / f"{name}_R2.trimmed.fq.gz")) for name in ("Bee", "The wasp")]
        self.assertEqual(self.app._all_samples(), new)
        self.assertEqual([self.app._sample_label(first) for first, _ in new], ["Bee", "The wasp"])
        self.assertIn(f"The trimmed reads are in {window.folder}", window.note.get())
        self.assertIn("They have taken the places", window.note.get())
        self.assertIn(str(window.folder), self.app.status.get())
        self.assertEqual(list((self.folder / "work").glob(".metapool-trim-*")), [])
        # once is enough: the list has the trimmed files now, and the page can be opened
        self.assertEqual([button.instate(["disabled"]) for button in (window.start_button, window.stop_button, window.page_button)], [True, True, False])
        with mock.patch.object(trim_window.program, "show_file") as shown:
            window.page_button.invoke()
        shown.assert_called_once_with(window.folder / "trimming.html")
        window.close()
        self.assertFalse(window.exists())
        self.assertIsNone(self.app._asked_by)

    def test_reads_that_were_cleaned_before_get_an_advice(self):
        self.assertEqual(self.open().note.get(), "")
        files = [(str(self.folder / f"{name}_R1.clean.fq.gz"), str(self.folder / f"{name}_R2.clean.fq.gz")) for name in ("Bee", "Wasp")]
        self.assertEqual(self.open(files).note.get(), "")               # by their names alone nothing is said
        (self.folder / "cleaning.json").write_text("{}", encoding="utf-8")
        window = self.open([files[0], self.files[1]])
        self.assertIn("Samples that MetaCleaner has cleaned already: 1.", window.note.get())
        self.assertEqual(str(window.words.cget("style")), "Warning.TLabel")
        self.assertFalse(window.start_button.instate(["disabled"]))     # an advice, no refusal

    def test_the_samples_stay_in_the_list_when_it_is_asked_for(self):
        window = self.open()
        window.instead.set(False)
        self.linux.next.append(Process(done(1, "Bee", 10, 10), done(2, "Wasp", 10, 10), outputs("Bee", "Wasp")))
        window.start()
        self.settle()
        self.assertEqual(self.app._all_samples(), self.files)
        self.assertNotIn("taken the places", window.note.get())

    def test_what_is_typed_is_asked_for_or_refused(self):
        window = self.open()
        for adapters, tail, shortest, words in (("ACGTN", "20", "33", "A, C, G and T"), ("Not cut", "x", "33", "Quality of the tails: a whole number"), ("Not cut", "20", "", "Shortest read: a whole number"),
                                                ("Not cut", "31", "33", "from 1 to 30"), ("Not cut", "20", "0", "from 1 to 1,000")):
            with self.subTest(adapters=adapters, tail=tail, shortest=shortest):
                for variable, value in ((window.adapters, adapters), (window.tail, tail), (window.shortest, shortest)):
                    variable.set(value)
                window.start()
                self.assertIn(words, window.note.get())
                self.assertEqual(str(window.words.cget("style")), "Warning.TLabel")
        self.assertEqual(self.linux.started, [])
        for typed, asked in (("Illumina Nextera", "nextera"), ("Not cut", "none"), (" acgtac, ggggtt ", "ACGTAC,GGGGTT"), ("", "auto")):
            window = self.open()
            window.adapters.set(typed)
            window.instead.set(False)
            window.parent.set(str(self.folder / "elsewhere"))
            self.linux.next.append(Process(outputs("Bee", "Wasp")))
            window.start()
            self.settle()
            self.assertEqual((self.linux.told("--adapters"), Path(self.linux.told("--out")).parent), (asked, self.folder / "elsewhere"))
            window.close()
        self.assertEqual(self.open().parent.get(), str(self.folder / "elsewhere"))       # the next dialog offers it again

    def test_a_failure_is_said_in_the_dialog_with_what_is_done(self):
        window = self.open()
        self.linux.next.append(Process(done(1, "Bee", 1000, 990), {"event": "sample", "number": 2, "total": 2, "label": "Wasp"},
                                       {"event": "refused", "message": "Wasp_R1.fastq.gz is damaged at read 7: its third line does not begin with +", "done": 1, "asked": 2, "folder": "/mnt/c/new"}, code=2))
        window.start()
        self.settle()
        self.assertEqual(window.note.get(), f"Wasp_R1.fastq.gz is damaged at read 7: its third line does not begin with +\nDone before that: 1 of 2 samples, in {window.folder}")
        self.assertEqual(str(window.words.cget("style")), "Warning.TLabel")
        self.assertEqual([row[-1] for row in self.rows(window)], ["trimmed", ""])
        self.assertEqual(self.app._all_samples(), self.files)
        self.assertFalse(window.start_button.instate(["disabled"]))
        page = window.folder / "trimming.html"
        window.shortest.set("x")
        window.start()              # refused before it begins: the page is that of the last one
        window.shortest.set("33")
        with mock.patch.object(trim_window.program, "show_file") as shown:       # the page says what is done
            window.page_button.invoke()
        shown.assert_called_once_with(page)
        # again, and it does not say of the new one what was done of the old
        self.linux.next.append(Process(code=1, errors="bash: no such file\nmetapool trim: it did not start\n"))
        window.start()
        self.settle()
        self.assertEqual(window.note.get(), "metapool trim: it did not start")
        self.assertTrue(window.page_button.instate(["disabled"]))

    def test_a_command_that_is_not_heard_any_more_is_stopped(self):
        window = self.open()
        process = Process(hold=True)

        def broken():
            yield json.dumps(done(1, "Bee", 10, 9)).encode() + b"\n"
            raise OSError(5, "Input/output error")
        process.stdout = broken()
        self.linux.next.append(process)
        with mock.patch.object(i18n, "save_setting", side_effect=PermissionError(13, "Permission denied")):       # the folder is not offered again: nothing more
            window.start()
            self.settle()
        process.stdin.close.assert_called()
        self.assertTrue(process.ended)
        self.assertIn("Input/output error", window.note.get())
        self.assertEqual(list((self.folder / "work").glob(".metapool-trim-*")), [])

    def test_stop_closes_the_input_of_the_command(self):
        window = self.open()
        process = Process({"event": "sample", "number": 1, "total": 2, "label": "Bee"}, code=2, hold=True, last=[{"event": "refused", "message": "Stopped as requested; nothing unfinished was published"}])
        self.linux.next.append(process)
        window.start()
        self.settle(lambda: window.tree.set("0", "state") == "being trimmed…")
        self.assertIn("Sample 1 of 2: Bee…", window.note.get())
        window.close()
        self.assertTrue(window.exists())
        self.assertIn("Wait until the current action ends", window.note.get())
        window.start()              # a second one is not started
        self.assertEqual(len(self.linux.started), 1)
        window.stop_button.invoke()
        self.settle()
        process.stdin.close.assert_called()
        self.assertEqual(window.note.get(), "Stopped as requested; nothing unfinished was published")
        self.assertEqual(str(window.words.cget("style")), "TLabel")
        self.assertEqual(window.tree.set("0", "state"), "")

    def test_the_main_window_closed_in_the_middle_leaves_nothing(self):
        window = self.open()
        process = Process({"event": "sample", "number": 1, "total": 2, "label": "Bee"}, code=2, hold=True, last=[{"event": "refused", "message": "Stopped"}])
        self.linux.next.append(process)
        window.start()
        self.settle(lambda: window.tree.set("0", "state") == "being trimmed…")
        tables = lambda: list((self.folder / "work").glob(".metapool-trim-*"))  # noqa: E731
        self.assertEqual(len(tables()), 1)
        with mock.patch.object(gui.messagebox, "askyesno", lambda title, text, **_: self.boxes.append(text) or True), mock.patch.object(self.app, "_finish_close") as finished:
            self.app.close()
            self.settle(lambda: finished.called)
            self.app._poll()
        self.assertEqual((self.boxes[-1], tables()), ("Stop the trimming and close MetaPool?", []))
        process.stdin.close.assert_called()
        self.assertEqual((window.pending, self.app._asked_by), (None, None))       # another start may keep the window open: the dialog is not at work for good
        self.assertFalse(window.start_button.instate(["disabled"]))

    def test_a_work_that_ends_while_the_question_of_closing_stands_there(self):
        window = self.open()
        process = Process(hold=True, last=[outputs("Bee", "Wasp")])
        self.linux.next.append(process)
        window.start()

        def answered(*_, **__):
            process.end(outputs("Bee", "Wasp"))
            self.settle()
            return True
        with mock.patch.object(gui.messagebox, "askyesno", answered), mock.patch.object(self.app, "_finish_close") as finished:
            self.app.close()
        finished.assert_called_once_with()

    def test_a_request_begun_as_the_last_one_ends_keeps_its_answers(self):
        """Painting the buttons lets a click in."""
        window, other, painted = self.open(), mock.Mock(), self.app._set_busy
        self.linux.next.append(Process(outputs("Bee", "Wasp")))
        window.start()

        def busy(active, **options):
            painted(active, **options)
            if not active:
                self.app._asked_by = other
        with mock.patch.object(self.app, "_set_busy", busy):
            self.settle()
        self.assertIs(self.app._asked_by, other)
        other.idle.assert_not_called()
        self.assertIsNone(window.pending)
        self.app._asked_by = None

    def test_the_button_says_what_is_needed_first(self):
        self.assertIsNone(self.open(samples=[]))
        self.assertIn("Add samples first", self.boxes[-1])
        with mock.patch.object(type(self.app), "using_wsl", False):
            self.assertIsNone(self.open())
        self.assertIn("connect to Linux first", self.boxes[-1])
        self.app._asked_by = object()
        self.assertIsNone(self.open())
        self.assertIn("Wait until", self.boxes[-1])
        self.app._asked_by = None

    def test_names_come_from_the_files_as_the_list_gives_them(self):
        for first, second, name in (("a/S1_R1.fastq.gz", "a/S1_R2.fastq.gz", "S1"), ("a/S1_L001_R1_001.fastq.gz", "a/S1_L001_R2_001.fastq.gz", "S1_L001"), ("S1_R1.clean.fq.gz", "S1_R2.clean.fq.gz", "S1"),
                                    ("one.fq", None, "one"), ("x_R1.fq", None, "x_R1")):
            with self.subTest(first=first):
                self.assertEqual(trim_window.common_name(first, second), name)
        window = self.open([(str(self.folder / "#7_R1.fq"), str(self.folder / "#7_R2.fq"))])
        self.linux.next.append(Process(outputs("7")))
        window.start()
        self.settle()
        self.assertTrue(self.linux.tables[0].startswith(" #7\t"))       # a line that begins with # is a remark there
        window.close()
        self.app._sample_labels[self.files[0][0]] = "\ufeff#8"           # the sign that a table may begin with
        window = self.open(self.files[:1])
        self.linux.next.append(Process(outputs("8")))
        window.start()
        self.settle()
        self.assertTrue(self.linux.tables[1].startswith("\ufeff#8\t"))


if __name__ == "__main__":
    unittest.main()
