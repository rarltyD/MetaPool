"""MetaGenus's window with an invented Linux: what it asks for, shows, keeps and refuses. The real one, on published reads:
tests/packaging/check_metagenus_window.py."""
import io
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import time
import tkinter as tk
import unittest
from unittest import mock

import no_boxes  # noqa: F401  (a message box nobody expects fails the test)
from metapool.genus import gui as window, primers, results_folder, samples as sample_table
from metapool.genus.route import Sample
from metapool.gui import i18n, program, theme
from metapool.platform import native


def entry(**more):
    return {"file": "x", "sequences": 589460, "length": {"middle": 401}, "sintax_mb": 955, "size_bytes": 250 << 20, **more}


def cut_entry(key, **more):
    pair = primers.PAIRS[key]
    return entry(forward=pair.forward, reverse=pair.reverse, shortest=pair.shortest, longest=pair.longest, **more)


REFERENCE = {"id": "silva-144", "name": "SILVA SSU Ref NR 99", "version": "144", "licence": "CC BY 4.0", "source": "https://www.arb-silva.de", "files": {
    "whole": entry(sequences=905628), "V3-V4": cut_entry("V3-V4")}}
CUT = {**REFERENCE, "files": {**REFERENCE["files"], "V4": cut_entry("V4", sequences=627566)}}


def run_record(name: str, when: str, *, samples=(), sequences=None, changed=None) -> dict:
    """What the window reads of an analysis' run.json."""
    pair = primers.PAIRS["V3-V4"]
    return {"name": name, "finished_utc": when, "samples": list(samples), "sequences": sequences or {"asvs_kept": 0},
            "settings": {"pair": {"key": pair.key, "region": pair.region, "names": pair.names, "forward": pair.forward, "reverse": pair.reverse}},
            "reference": {"name": "SILVA SSU Ref NR 99", "version": "144"}, "usual_settings_changed": changed or {}}


class Process:
    """A command that says `events` and ends with `code`; with hold=True it goes on until its input is closed."""

    def __init__(self, *events, code=0, errors="", hold=False):
        self.lines, self.code, self.stderr = queue.Queue(), code, io.BytesIO(errors.encode("utf-8"))
        for event in events:
            self.lines.put(json.dumps(event).encode("utf-8") + b"\n")
        self.stdin = mock.Mock()
        self.stdin.close.side_effect = lambda: self.lines.put(None)
        if not hold:
            self.lines.put(None)
        self.stdout = iter(self.lines.get, None)

    def wait(self, timeout=None):
        return self.code


class Linux:
    name = "Test-Linux"

    def __init__(self, *references):
        self.references, self.asked, self.started, self.next, self.suggested = list(references), [], [], [], {}

    def run_json(self, *arguments):
        self.asked.append(arguments)
        return self.suggested if "suggest" in arguments else self.references

    def start(self, *arguments):
        self.started.append(list(arguments))
        self.table = Path(arguments[arguments.index("--samples") + 1]) if "--samples" in arguments else None
        return self.next.pop(0)


class WindowTest(unittest.TestCase):
    LANGUAGE = "en"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.addCleanup(i18n.set_language, i18n.language())
        self.addCleanup(theme.select, theme.name())
        self.said, self.yes = [], True
        for target, name, answer in ((window.messagebox, "showinfo", None), (window.messagebox, "askyesno", lambda: self.yes)):
            patched = mock.patch.object(target, name, side_effect=lambda title, text, answer=answer, **_: self.said.append(text) or (answer and answer()))
            patched.start()
            self.addCleanup(patched.stop)
        forms = mock.patch.object(window, "linux_form", side_effect=str)     # the invented Linux reads this computer's own paths
        forms.start()
        self.addCleanup(forms.stop)
        self.linux = Linux(REFERENCE)

    def open(self, linux=None, *, references=None) -> window.GenusApp:
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display unavailable: {error}")
        root.withdraw()
        self.errors = []
        app = window.GenusApp(root, self.folder, language=self.LANGUAGE, linux=linux or self.linux)
        root.report_callback_exception = lambda kind, value, trace: self.errors.append(value)
        self.addCleanup(self.closed, app)
        self.until(app, lambda: app.references == ((linux or self.linux).references if references is None else references))
        return app

    @staticmethod
    def closed(app) -> None:
        """The window goes, and what it had put off with it."""
        if not app._closed:
            for later in app.root.tk.splitlist(app.root.tk.call("after", "info")):
                app.root.tk.call("after", "cancel", later)
            app.root.destroy()
            app._closed = True

    def until(self, app, done, seconds=60.0):
        limit = time.monotonic() + seconds
        while time.monotonic() < limit and not done():
            app.root.update()
            time.sleep(0.005)
        app.root.update()
        self.assertTrue(done(), "the window did not come to it in time")
        self.assertEqual(self.errors, [])

    def files(self, *names) -> list[Path]:
        made = [self.folder / "reads" / name for name in names]
        for path in made:
            path.parent.mkdir(exist_ok=True)
            path.touch()
        return made

    def filled(self) -> window.GenusApp:
        """Two samples and a negative control, in groups."""
        app = self.open()
        app._add_paths(self.files("a_R1.fastq.gz", "a_R2.fastq.gz", "b_R1.fastq.gz", "b_R2.fastq.gz", "k_R1.fastq.gz", "k_R2.fastq.gz"))
        for sample, group in zip(app.samples, ("spring", "autumn", "")):
            sample.group, sample.control = group, not group
        app._show_samples()
        return app


class StartTests(WindowTest):
    def test_the_first_start_says_what_to_do_and_starts_nothing(self):
        app = self.open(Linux())
        self.assertIn("No reference is prepared yet", app.reference_text.get())
        for empty, words in ((app.samples_empty, "Add the files of the samples"), (app.references_empty, "No reference is prepared yet"),
                             (app.finished_empty, "No finished analyses yet.")):
            self.assertEqual(empty.winfo_manager(), "place")
            self.assertTrue(empty.cget("text").startswith(words), empty.cget("text"))
        self.assertEqual((app.count_text.get(), app._count_line.winfo_manager()), ("", ""))
        self.assertTrue(app.report_button.instate(["disabled"]))
        app.start("run")
        self.assertEqual(self.said, ["Choose a reference, or prepare one.\nAdd samples."])
        self.assertIsNone(app.process)

    def test_without_metapools_linux_the_window_opens_and_says_so(self):
        (self.folder / "wsl-worker.json").write_text("{}", encoding="utf-8")
        root = tk.Tk()
        root.withdraw()
        app = window.GenusApp(root, self.folder, language="en")
        self.addCleanup(self.closed, app)
        self.assertIn("runtime was not found", app.status.get())
        self.assertEqual(app.shell.linux_text.get(), "Linux is not connected")
        app.start("check")
        app.reference_dialog()
        self.assertIn("No MetaPool Linux runtime.", self.said[0])
        self.assertIsNone(app._dialog)

    def test_the_command_runs_the_code_of_this_folder_in_the_runtime(self):
        linux = window.Linux.__new__(window.Linux)
        linux.project_root, linux.config = Path("C:/MetaPool"), {"distribution": "MetaPool-Ubuntu", "user": "metapool", "linux_root": "/home/metapool/v18"}
        argv = linux.argv("references", "--json")
        self.assertIn("-m metapool.genus.cli --runtime", next(one for one in argv if "launch-python" in one))
        self.assertEqual(argv[-4], "/home/metapool/v18")
        self.assertEqual(argv[-2:], ["references", "--json"])

    def test_linux_answers_or_does_not(self):
        away = mock.patch.object(self.linux, "run_json", side_effect=RuntimeError("the runtime is away"))
        with away:
            app = self.open(references=[])
            self.until(app, lambda: app._connected is not None)
            self.assertEqual((app.shell.linux_text.get(), app.status.get(), app._failed), ("Linux is not connected", "the runtime is away", True))
        app.refresh_references()
        self.until(app, lambda: app.references)
        answers = "Ready to work" if native.HERE else "Linux connected"
        self.assertEqual(app.shell.linux_text.get(), answers)
        app.say("x")
        with away:                          # one question that fails: Linux itself has answered before
            app.refresh_references()
            self.until(app, lambda: app.status.get() == "the runtime is away")
        self.assertEqual(app.shell.linux_text.get(), answers)


class PrimerCardTests(WindowTest):
    def choose(self, app, key):
        app.pair_box.current(list(window.pair_names()).index(key))
        app._choose_pair()

    def test_a_reference_that_is_not_cut_for_the_primers_can_be_cut(self):
        app = self.open()
        self.assertIn("589,460 sequences between these primers. Licence: CC BY 4.0", app.reference_text.get())
        self.assertEqual(app.cut_button.winfo_manager(), "")
        self.choose(app, "V4")
        self.assertIn("is not cut for these primers yet", app.reference_text.get())
        self.assertEqual(app.cut_button.winfo_manager(), "grid")
        self.linux.next = [Process({"event": "step", "text": "Cutting it to the region V4…"}, {"event": "done", "text": "The reference silva-144 is ready", "reference": CUT})]
        app.cut_button.invoke()
        self.assertEqual(self.linux.started, [["--language", "en", "cut-reference", "--reference", "silva-144", "--pair", "V4", "--threads", app.threads.get()]])
        self.until(app, lambda: app.process is None)
        self.assertEqual((app.status.get(), app.cut_button.winfo_manager()), ("The reference silva-144 is ready", ""))
        self.assertIn("627,566 sequences", app.reference_text.get())

    def test_primers_of_the_users_own(self):
        app = self.open()
        self.choose(app, primers.CUSTOM)
        self.assertEqual(app.own_row.winfo_manager(), "grid")
        self.assertIn("need both sequences", app.pair_text.get())
        for key, value in (("forward", "5'-CCTACGGGNGGCWGCAG-3'"), ("reverse", "gactachvgggtatctaatcc"), ("shortest", "3oo"), ("longest", "480")):
            app.own[key].set(value)
        self.assertEqual(app.pair_text.get(), "Letters between the primers: from 50 to 2000, not 3oo")
        app.own["shortest"].set(" 350 ")
        self.assertIn("350 to 480 letters between them", app.pair_text.get())
        self.assertEqual(app._pair_options(), ["--pair", "custom", "--forward", "CCTACGGGNGGCWGCAG", "--reverse", "GACTACHVGGGTATCTAATCC", "--shortest", "350", "--longest", "480"])
        self.assertIn("589,460", app.reference_text.get())       # the same primers as the reference was cut with
        self.assertEqual(app.own["forward"].get(), "5'-CCTACGGGNGGCWGCAG-3'")
        self.choose(app, "V3-V4")
        self.assertEqual((app.own_row.winfo_manager(), app._pair_options()), ("", ["--pair", "V3-V4"]))


    def test_a_reference_is_chosen_on_either_page(self):
        other = {**REFERENCE, "id": "gtdb-226", "name": "GTDB", "version": "226", "files": {"whole": entry(sequences=61000, size_bytes=90 << 20)}}
        app = self.open(Linux(other, REFERENCE))
        self.assertEqual([app.reference_tree.item(row, "values") for row in app.reference_tree.get_children()], [
            ("GTDB", "226", "gtdb-226", "", "61,000", "CC BY 4.0", "90 MiB"),
            ("SILVA SSU Ref NR 99", "144", "silva-144", "V3-V4", "905,628", "CC BY 4.0", "0.5 GiB")])
        self.assertEqual((app.reference_id.get(), app.reference_tree.selection()), ("gtdb-226", ("0",)))
        app.reference_tree.selection_set("1")
        app.root.update()
        self.assertEqual((app.reference_id.get(), app.reference_box.get()), ("silva-144", "SILVA SSU Ref NR 99 144 (silva-144)"))
        app.reference_box.current(0)
        app.reference_box.event_generate("<<ComboboxSelected>>")
        app.root.update()
        self.assertEqual((app.reference_id.get(), app.reference_tree.selection()), ("gtdb-226", ("0",)))


class SampleCardTests(WindowTest):
    def test_files_become_samples_by_their_names(self):
        app = self.open()
        names = ["bee1_S1_L001_R1_001.fastq.gz", "bee1_S1_L001_R2_001.fastq.gz", "bee2_1.fq", "bee2_2.fq", "alone.fastq", "genome.fasta"]
        app._add_paths(self.files(*names))
        self.assertEqual([(sample.label, len(sample.files)) for sample in app.samples], [("bee1", 2), ("bee2", 2)])
        self.assertEqual(app.status.get(), "Samples added: 2. Left out, for there is no second file: alone.fastq")
        app._add_paths(self.files(*names[:4]))
        self.assertEqual((len(app.samples), app.status.get()), (2, "Samples added: 0."))
        app._add_paths(self.files("alone.fastq"))
        self.assertEqual((len(app.samples), self.said), (2, ["Samples with two files of reads and samples with one cannot be analysed together"]))
        app._add_paths(self.files("genome.fasta"))
        self.assertEqual(self.said[-1], "There are no FASTQ files (.fastq, .fq, .gz or not).")

    def test_two_files_of_other_names_are_asked_about(self):
        app = self.open()
        app._add_paths(self.files("forward.fq", "reverse.fq"))
        self.assertEqual([len(sample.files) for sample in app.samples], [2])
        app.clear_samples()
        self.yes = False
        app._add_paths(self.files("forward.fq", "reverse.fq"))
        self.assertEqual([(sample.label, len(sample.files)) for sample in app.samples], [("forward", 1), ("reverse", 1)])
        app.clear_samples()
        asked = []                              # the names do not say which is R1: the question does, and «No» turns them round
        with mock.patch.object(window.messagebox, "askyesno", lambda _, text, **more: asked.append(text) or len(asked) == 2):
            app._add_paths(self.files("a_back.fq", "z_forth.fq"))
        self.assertEqual([text.split("\n")[-2:] for text in asked], [["R1: a_back.fq", "R2: z_forth.fq"], ["R1: z_forth.fq", "R2: a_back.fq"]])
        self.assertEqual([(sample.label, [path.name for path in sample.files]) for sample in app.samples], [("z_forth", ["z_forth.fq", "a_back.fq"])])

    def test_what_is_typed_goes_to_the_chosen_rows(self):
        app = self.filled()
        self.assertEqual(app.count_text.get(), "Samples: 2; negative controls: 1; groups: autumn 1, spring 1")
        self.assertTrue(all(box.instate(["disabled"]) for box in app.mark_boxes.values()))
        app.sample_tree.selection_set("0", "1")
        app.root.update()
        self.assertEqual(app.marks["group"].get(), "")          # two rows, two groups
        self.assertTrue(app.mark_boxes["label"].instate(["disabled"]))
        app.marks["run"].set("plate 1")
        self.assertEqual([(sample.group, sample.run) for sample in app.samples], [("spring", "plate 1"), ("autumn", "plate 1"), ("", "")])
        app.sample_tree.selection_set("2")
        app.root.update()
        self.assertEqual((app.marks["label"].get(), app.marks["control"].get()), ("k", True))
        app.marks["label"].set("water")
        app.marks["control"].set(False)
        self.assertEqual((app.samples[2].label, app.samples[2].control), ("water", False))
        self.assertEqual(app.sample_tree.item("2", "values")[:4], ("water", "", "", ""))
        self.assertEqual(app.count_text.get(), "Samples: 3; negative controls: 0; groups: No group 1, autumn 1, spring 1")
        app.remove_samples()
        self.assertEqual([sample.label for sample in app.samples], ["a", "b"])

    def test_tables_with_files_and_without(self):
        app, table = self.filled(), self.folder / "table.csv"
        table.write_text("sample;group;control\na;x;\nk;;yes\n", encoding="utf-8")
        with mock.patch.object(window.filedialog, "askopenfilename", return_value=str(table)):
            app.add_table()
            self.assertEqual((app.status.get(), app.samples[0].group), ("The table has groups for 2 of 3 samples.", "x"))
            files = self.files("a_R1.fastq.gz", "a_R2.fastq.gz", "n_R1.fastq.gz", "n_R2.fastq.gz")
            table.write_text(f"sample\treads1\treads2\tgroup\nfirst\t{files[0]}\t{files[1]}\ty\nnew\t{files[2]}\t{files[3]}\tz\n", encoding="utf-8")
            app.add_table()         # the table says more of the first than the list had
            self.assertEqual([(sample.label, sample.group) for sample in app.samples], [("first", "y"), ("b", "autumn"), ("k", ""), ("new", "z")])
            one, two, three, four = self.files("p.fq", "q.fq", "r.fq", "s.fq")
            app.samples.insert(1, Sample("wrong pair", (one, two)))
            table.write_text(f"sample\treads1\treads2\nB\t{two}\t{four}\nA\t{one}\t{three}\n", encoding="utf-8")
            app.add_table()         # its two files are of two samples: neither was to push the other out
            self.assertEqual([(sample.label, [path.name for path in sample.files]) for sample in app.samples[1:3]],
                             [("B", ["q.fq", "s.fq"]), ("A", ["p.fq", "r.fq"])])
            self.assertEqual((len(app.samples), app.status.get()), (6, "Samples added: 1."))
            table.write_text("no titles", encoding="utf-8")
            app.add_table()
        self.assertIn("begins with a line of titles", self.said[-1])

    @unittest.skipUnless(os.name == "nt", "drives are Windows's")
    def test_a_table_written_in_linux_names_the_files_of_this_computer(self):
        self.assertEqual(window.on_this_computer("/mnt/c/reads/a.fq"), Path("C:/reads/a.fq"))
        self.assertEqual(window.on_this_computer("C:\\reads\\a.fq"), Path("C:/reads/a.fq"))
        self.assertEqual(window.on_this_computer("a.fq"), Path("a.fq"))


class RunTests(WindowTest):
    FINDINGS = {"event": "findings", "samples": [{"label": name, "primers": 0.97, "turned": 0.0, "lengths": [301, 301]} for name in "abk"],
                "problems": [], "warnings": ["A note"]}

    def notes(self, app):
        return [str(line.cget("text")) for line in app.notes.winfo_children()] if app.notes.winfo_manager() else []

    def test_a_check_shows_what_was_seen_until_something_changes(self):
        app = self.filled()
        self.linux.next = [Process(self.FINDINGS)]
        app.check_button.invoke()
        started, table = self.linux.started[0], self.linux.table
        self.assertEqual(started, ["--language", "en", "check", "--reference", "silva-144", "--pair", "V3-V4", "--threads", app.threads.get(), "--samples", str(table)])
        self.assertEqual([(sample.label, sample.group, sample.control) for sample in sample_table.read(table)], [("a", "spring", False), ("b", "autumn", False), ("k", "", True)])
        self.assertTrue(app.start_button.instate(["disabled"]) and app.check_button.instate(["disabled"]) and app.stop_button.instate(["!disabled"]))
        self.assertEqual([button.winfo_manager() for button in (app.check_button, app.start_button, app.stop_button)], ["", "", "pack"])
        self.until(app, lambda: app.process is None)
        self.assertFalse(table.exists())
        self.assertEqual(app.status.get(), "The primers are where they should be; the analysis can begin.")
        self.assertEqual(app.sample_tree.item("0", "values")[4:6], ("97%", "301 / 301"))
        self.assertEqual(self.notes(app), ["A note"])
        self.assertEqual([button.winfo_manager() for button in (app.check_button, app.start_button, app.stop_button)], ["pack", "pack", ""])
        app.sample_tree.selection_set("0")
        app.root.update()
        for name in ("b", "be", "bee"):     # a name does not change what the reads are, nor whose: the first of these is another sample's
            app.marks["label"].set(name)
        app._show_samples()
        self.assertEqual([app.sample_tree.item(row, "values")[4] for row in "012"], ["97%"] * 3)
        app.pair_box.current(1)
        app._choose_pair()
        self.assertEqual((app.sample_tree.item("0", "values")[4], self.notes(app)), ("", []))

    def test_a_check_is_of_the_files_it_was_asked_about(self):
        """Files put in under the same name while it looked: what it found was shown as theirs."""
        app = self.filled()
        held = Process(hold=True)
        self.linux.next = [held]
        app.check_button.invoke()
        app.sample_tree.selection_set("0")
        app.root.update()
        app.remove_samples()
        app._add([Sample("a", tuple(self.files("other_R1.fq", "other_R2.fq")))])
        held.lines.put(json.dumps(self.FINDINGS).encode("utf-8") + b"\n")
        held.lines.put(None)
        self.until(app, lambda: app.process is None)
        self.assertEqual({app.sample_tree.item(row, "values")[4] for row in app.sample_tree.get_children()}, {""})
        self.assertEqual((self.notes(app), app.status.get()), ([], "The list or the primers were changed while the reads were "
                                                                    "looked at: check the reads again."))

    def test_a_refusal_longer_than_a_pipe_holds_ends_the_work(self):
        """The one pipe was read to its end before the other: a command with 80 KB to say on the second waited for good."""
        app = self.filled()
        code = ("import sys; print('{\"event\": \"step\", \"text\": \"x\"}', flush=True); sys.stderr.write('n' * 300000 + '\\nMetaGenus: no'); "
                "sys.stderr.flush(); print('{\"event\": \"step\", \"text\": \"y\"}'); sys.exit(2)")
        self.linux.next = [subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)]
        app.start("check")
        process = app.process
        self.until(app, lambda: app.process is None)
        self.assertEqual(app.status.get(), "Not done: no")
        for pipe in (process.stdin, process.stdout, process.stderr):
            pipe.close()

    def test_a_check_with_a_problem(self):
        app = self.filled()
        self.linux.next = [Process({**self.FINDINGS, "problems": ["The primers are not there: a"]}, code=2)]
        app.start("check")
        self.until(app, lambda: app.process is None)
        self.assertEqual(app.status.get(), "The analysis cannot begin like this: see ⚠ under the samples.")
        self.assertEqual(self.notes(app), ["⚠ The primers are not there: a", "A note"])
        self.assertEqual(str(app.shell._words.cget("style")), "Side.Error.TLabel")
        app.start_button.invoke()               # what is started next is not red

    def test_an_analysis_from_the_button_to_the_list(self):
        app = self.filled()
        app.job_name.set(" --bees ")
        app.options["present_reads"].set("5")
        app.options["organelles"].set(False)
        done = {"event": "done", "text": "Done: 3 ASVs, 60 of 100 reads kept", "folder": "/mnt/x/MetaGenus-results/bees_2", "asvs": 3, "reads": 100, "kept": 60}
        for number, when in (("1", "2026-12-24T10:00:00+00:00"), ("2", "2026-12-24T11:00:00+00:00")):
            made = results_folder(self.folder) / f"bees_{number}"
            made.mkdir(parents=True)
            (made / "run.json").write_text(json.dumps(run_record("bees", when, samples=[{"counts": {"reads": 100, "kept": 60}}], sequences={"asvs_kept": 3})))
        self.linux.next = [Process(self.FINDINGS, {"event": "step", "text": "a: 60 of 100 reads are good", "share": 0.5}, done, hold=True)]
        app.start_button.invoke()
        self.assertEqual(self.linux.started[0][2:], [
            "run", "--reference", "silva-144", "--pair", "V3-V4", "--threads", app.threads.get(), "--no-organelles", "--present-reads", "5",
            "--samples", str(self.linux.table), "--out", str(results_folder(self.folder)), "--name=--bees"])
        self.until(app, lambda: app.progress["value"] == 50.0)
        self.assertEqual((app.status.get(), app.progress.winfo_manager()), ("a: 60 of 100 reads are good", "grid"))
        self.assertTrue(app.shell.note.get().startswith("time 0:00:0"), app.shell.note.get())
        app.process.lines.put(None)
        self.until(app, lambda: app.process is None and app.finished_tree.get_children())
        self.assertEqual((app.status.get(), app.progress.winfo_manager(), app.tabs.index(app.tabs.select())), (done["text"], "", 2))
        self.assertEqual([app.finished_tree.item(row, "values")[2:] for row in app.finished_tree.get_children()], [("1", "100", "60%", "3")] * 2)
        self.assertEqual(app.finished_tree.selection(), ("bees_2",))
        app.root.update()
        self.assertEqual(app.finished_about.get(), "Primers: V3-V4, 341F/805R. Reference: SILVA SSU Ref NR 99 144. Settings: all as usual.")
        with mock.patch.object(program, "show_file") as shown:
            app.open_out()
            (results_folder(self.folder) / "bees_2" / "report.html").touch()
            app.open_report()
        self.assertEqual([call.args[0].name for call in shown.call_args_list], ["bees_2", "report.html"])

    def test_a_refusal_and_a_stop_are_said(self):
        app = self.filled()
        self.linux.next = [Process({"event": "refused", "message": "x"}, code=2, errors="noise\nMetaGenus: The analysis does not begin: x\n")]
        app.start("run")
        self.until(app, lambda: app.process is None)
        self.assertEqual((app.status.get(), app._failed), ("Not done: The analysis does not begin: x", True))
        process = Process(code=2, errors="MetaGenus: Stopped as requested; nothing unfinished was published", hold=True)
        self.linux.next = [process]
        app.start("run")
        app.stop_button.invoke()
        process.stdin.close.assert_called_once()
        self.until(app, lambda: app.process is None)
        self.assertEqual((app.status.get(), app._failed), ("Not done: Stopped as requested; nothing unfinished was published", False))

    def test_a_wrong_setting_starts_nothing_and_is_named(self):
        app = self.filled()
        for value in ("99", "one", ""):
            app.options["expected_errors"].set(value)
            app.start("run")
            self.assertEqual(self.said[-1], f"expected errors allowed in a merged read: from 0.1 to 10.0, not {'99.0' if value == '99' else value or '–'}")
        self.assertEqual(self.linux.started, [])
        self.assertEqual(app.more_text.get(), "changed: 1")
        app.options["expected_errors"].set("0,5")          # as it is typed in half of the languages
        self.assertEqual(app._value(next(item for item in window.OPTIONS if item.name == "expected_errors")), 0.5)
        self.assertIn("usual: 1.0", app.setting_words["expected_errors"].cget("text"))
        app.usual_button.invoke()
        self.assertEqual((app.more_text.get(), app.usual_button.winfo_manager()), ("all as usual", ""))
        app.threads.set("0")
        app.start("run")
        self.assertIn("CPU threads: from 1 to 256", self.said[-1])

    def test_closing_while_it_works_asks_and_keeps_what_was_typed(self):
        app = self.filled()
        process = Process(hold=True)
        self.linux.next = [process]
        app.start("run")
        self.yes = False
        app.close()
        self.assertEqual((app._closed, self.said), (False, ["Work is running. Stop it and close MetaGenus?"]))
        process.stdin.close.assert_not_called()
        self.yes = True
        app.close()
        process.stdin.close.assert_called_once()
        self.assertTrue(app._closed)
        self.assertEqual(list((self.folder / "work").glob(".metagenus-samples-*")), [])


class KeepingTests(WindowTest):
    def test_the_next_start_finds_the_samples_and_what_was_changed(self):
        app = self.filled()
        app.pair_box.current(1)
        app._choose_pair()
        for variable, value in ((app.job_name, "весна"), (app.threads, "3"), (app.options["least_reads"], "4"), (app.own["forward"], "ACGT")):
            variable.set(value)
        kept = [(sample.label, sample.files, sample.group, sample.control) for sample in app.samples]
        app.close()
        app = self.open()
        self.assertEqual([(sample.label, sample.files, sample.group, sample.control) for sample in app.samples], kept)
        self.assertEqual((app.pair_key.get(), app.job_name.get(), app.threads.get(), app.options["least_reads"].get(), app.own["forward"].get(), app.more_text.get()),
                         ("V4", "весна", "3", "4", "ACGT", "changed: 1"))

    @unittest.skipUnless(os.name == "nt", "a drive of Windows")
    def test_the_next_start_finds_the_files_of_a_table_written_in_linux(self):
        file, table = self.folder / "a.fq", self.folder / "table.tsv"
        table.write_text(f"sample\treads1\na\t/mnt/{file.drive[0].lower()}{file.as_posix()[2:]}\n", encoding="utf-8")
        app = self.open()
        with mock.patch.object(window.filedialog, "askopenfilename", return_value=str(table)):
            app.add_table()
        self.assertEqual([sample.files for sample in app.samples], [(file,)])
        app.close()
        self.assertEqual([sample.files for sample in self.open().samples], [(file,)])

    def test_a_damaged_memory_is_a_new_window(self):
        memory = self.folder / "work" / "genus-window.json"
        memory.parent.mkdir()
        for text in ("{", "[]", '{"samples": 5}', '{"samples": [{"label": "x"}]}'):
            memory.write_text(text, encoding="utf-8")
            app = self.open()
            self.assertEqual((app.samples, app.pair_key.get()), ([], "V3-V4"))
            self.closed(app)

    def test_another_language_keeps_everything_in_sight(self):
        app = self.filled()
        app.options["draws"].set("50")
        app.more_button.invoke()
        self.assertTrue(app._unfolded)
        app.sample_tree.selection_set("1")
        app.language_choice.set(i18n.LANGUAGES["ru"])
        app.change_language()
        app.root.update()
        self.assertEqual(self.errors, [])
        self.assertEqual((i18n.language(), app._unfolded, app.options["draws"].get(), len(app.sample_tree.get_children())), ("ru", True, "50", 3))
        self.assertIn("SILVA", app.reference_box.get())
        self.assertEqual(json.loads((self.folder / "work" / "gui-settings.json").read_text(encoding="utf-8"))["language"], "ru")

    def test_finished_analyses_are_listed_newest_first_and_other_folders_do_not_hide_them(self):
        folder = self.folder / "results"
        for name, when in (("old", "2026-12-01T10:00:00+00:00"), ("new", "2026-12-24T10:00:00+00:00")):
            (folder / name).mkdir(parents=True)
            (folder / name / "run.json").write_text(json.dumps(run_record(name, when)))
        for name, text in (("broken", "{"), ("another", "{}"), ("list", "[]"),       # and one killed before it had its name
                           (".half.unfinished-0a1b2c3d", json.dumps(run_record("half", "2026-12-25T10:00:00+00:00")))):
            (folder / name).mkdir()
            (folder / name / "run.json").write_text(text)
        (folder / "a file.txt").touch()
        self.assertEqual([one["name"] for one in window.finished_analyses(folder)], ["new", "old"])
        self.assertEqual(window.finished_analyses(folder / "nothing"), [])

    def test_the_newest_analysis_is_chosen_at_the_start(self):
        # no row was: «Open report» was there to press, and did nothing
        for name, when in (("old", "2026-12-01T10:00:00+00:00"), ("new", "2026-12-24T10:00:00+00:00")):
            made = results_folder(self.folder) / name
            made.mkdir(parents=True)
            (made / "run.json").write_text(json.dumps(run_record(name, when, changed={"draws": 50} if name == "new" else {})))
            (made / "report.html").touch()
        app = self.open()
        self.until(app, lambda: app.finished_tree.selection())
        app.root.update()
        self.assertEqual(app.finished_tree.selection(), ("new",))
        self.assertIn("Settings: changed: 1.", app.finished_about.get())
        with mock.patch.object(program, "show_file") as shown:
            app.report_button.invoke()
        self.assertEqual(shown.call_args.args[0], results_folder(self.folder) / "new" / "report.html")


class ReferenceDialogTests(WindowTest):
    def dialog(self, app) -> window.ReferenceDialog:
        app.reference_dialog()
        return app._dialog

    def test_silva_fills_the_fields_and_is_prepared_for_the_ticked_primers(self):
        self.linux.suggested = {"form": "SILVA, since release 144", "problem": "", "headers": ["A.1.2 Bacteria;x"], "id": "silva-144", "name": "SILVA SSU Ref NR 99",
                                "version": "144", "licence": "CC BY 4.0", "source": "https://www.arb-silva.de", "citation": "Quast C, et al."}
        app = self.open(Linux())
        app.linux.suggested = self.linux.suggested
        dialog, file = self.dialog(app), self.files("SILVA_144.fasta.gz")[0]
        dialog.prepare()
        self.assertEqual(dialog.said.get(), "Fill in every field.")
        with mock.patch.object(window.filedialog, "askopenfilename", return_value=str(file)):
            dialog.browse("fasta", "x")
        self.until(app, lambda: dialog.fields["id"].get() == "silva-144")
        self.assertEqual(app.linux.asked[-1], ("--language", "en", "suggest", "--fasta", str(file)))
        self.assertIn("Recognised: SILVA, since release 144", dialog.said.get())
        self.assertEqual([part.winfo_manager() for part in dialog.lines["fields"]], ["", ""])
        self.assertEqual({key: ticked.get() for key, ticked in dialog.pairs.items()}, {"V3-V4": True, "V4": False, "V1-V2": False, "V4-V5": False, "V5-V7": False})
        dialog.pairs["V4"].set(True)
        app.linux.next = [Process({"event": "done", "text": "The reference silva-144 is ready", "reference": CUT})]
        dialog.prepare()
        self.assertEqual(app.linux.started[0], [
            "--language", "en", "prepare-reference", "--fasta", str(file), "--name=SILVA SSU Ref NR 99", "--version=144", "--source=https://www.arb-silva.de",
            "--licence=CC BY 4.0", "--citation=Quast C, et al.", "--id=silva-144", "--pair", "V3-V4", "--pair", "V4", "--threads", app.threads.get()])
        self.until(app, lambda: app.process is None)
        self.assertEqual((app.reference_id.get(), app.reference_box.get()), ("silva-144", "SILVA SSU Ref NR 99 144 (silva-144)"))

    def test_an_unknown_form_asks_for_its_fields(self):
        self.linux.suggested = {"form": "", "problem": "MetaGenus does not know this", "headers": ["s1 a;b;c"]}
        app = self.open()
        dialog, file = self.dialog(app), self.files("mine.fa")[0]
        dialog.fields["fasta"].set(str(file))
        dialog.look()
        self.until(app, lambda: dialog.said.get().startswith("MetaGenus does not know this"))
        self.assertEqual([part.winfo_manager() for part in dialog.lines["fields"]], ["grid", "grid"])
        for key, value in (("name", "Mine"), ("version", "1"), ("source", "me"), ("licence", "none"), ("id", "mine"), ("fields", "dpg")):
            dialog.fields[key].set(value)
        self.linux.next = [Process(code=2, errors="MetaGenus: no")]
        dialog.prepare()
        self.assertIn("--fields=dpg", self.linux.started[0])
        self.until(app, lambda: app.process is None)
        self.assertEqual(app.status.get(), "Not done: no")
        dialog = self.dialog(app)           # what was typed of one file's headers was sent, out of sight, with another file
        dialog.fields["fasta"].set("one")
        dialog.fields["fields"].set("dpg")
        dialog.fields["fasta"].set("another")
        self.assertEqual(dialog.fields["fields"].get(), "")
        dialog.window.destroy()

    def test_primers_of_the_users_own_are_cut_too(self):
        app = self.open()
        app.pair_box.current(len(primers.PAIRS))
        app._choose_pair()
        for key, value in (("forward", "ACGTACGTACGT"), ("reverse", "TTTTACGTACGT"), ("shortest", "100"), ("longest", "300")):
            app.own[key].set(value)
        dialog = self.dialog(app)
        self.assertTrue(dialog.pairs[primers.CUSTOM].get())
        for key in ("fasta", "name", "version", "source", "licence", "id"):
            dialog.fields[key].set("x")
        self.linux.next = [Process(code=1, errors="no")]
        dialog.prepare()
        self.assertEqual(self.linux.started[0][-12:-2], ["--pair", "custom", "--forward", "ACGTACGTACGT", "--reverse", "TTTTACGTACGT", "--shortest", "100", "--longest", "300"])
        self.until(app, lambda: app.process is None)


if __name__ == "__main__":
    unittest.main()
