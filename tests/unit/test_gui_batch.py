"""Real Tk widgets of the restyled window: batch samples and their results."""
import json
from pathlib import Path
import re
import tempfile
import threading
from types import SimpleNamespace
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import patch

import no_boxes  # noqa: F401  (a message box nobody expects fails the test)
from metapool.gui import i18n
from metapool.gui.app import ALL_SAMPLES, BATCH_EXPORT, STATE_LABELS, MetaPoolApp, history_state_label
from metapool.platform.process import ProcessCancelled
from metapool.results.batch import split_batch
from metapool.results.report import build_report
from metapool.runtime.jobs import JobController
from test_tables import bar_of, longest_bar


def press(widget, sequence):
    """Runs what is bound to `sequence` of the widget: Tk makes no key events in a window that is not shown."""
    script = widget.bind(sequence)
    assert script, f"nothing is bound to {sequence}"
    widget.tk.call(re.search(r"\[(\S+) %#", script)[1], sequence)


class HistoryLabelTests(unittest.TestCase):
    def setUp(self):
        i18n.set_language("ru")

    def test_interrupted_job_is_not_shown_as_still_saving(self):
        stale = {"state": "finalizing", "can_resume": True}
        self.assertEqual(history_state_label(stale, active=False), "Прервано — можно возобновить")
        self.assertEqual(history_state_label(stale, active=True), "Сохраняются результаты")
        # A job whose owner still holds the lock keeps its live stage label.
        self.assertEqual(history_state_label({"state": "running", "can_resume": False}, active=False),
                         i18n.t(STATE_LABELS["running"]))
        self.assertEqual(history_state_label({"state": "completed", "can_resume": False}, active=False), "Завершено")

    def test_history_columns_and_calm_stop_message(self):
        from metapool.gui.app import history_mode, history_samples, history_started, readable_error
        record = {"spec": {"mode": "greedy_replay", "profile": {"mode": "greedy"}, "extra_samples": [["a", None]]}}
        self.assertEqual(history_started("20261020-194320-b00797edf33e"), "2026-10-20 19:43")
        self.assertEqual(history_mode(record), "Greedy, по частям")
        self.assertEqual(history_mode({"spec": {"mode": "monolithic", "profile": {"mode": "mem"}}}), "MEM, целый индекс")
        self.assertEqual(history_mode({"spec": {"mode": "experimental_parts", "profile": {"mode": "mem"}}}), "MEM")
        self.assertEqual(history_mode({}), "")
        self.assertEqual(history_samples(record), "2")
        self.assertEqual(history_samples({"spec": {"mode": "monolithic"}}), "1")
        i18n.set_language("en")
        try:
            for error, words in (
                    (RuntimeError("ProcessCancelled: Analysis was cancelled"), "Analysis stopped as requested; completed parts are"),
                    (ProcessCancelled("Analysis was cancelled"), "Analysis stopped as requested; completed parts are kept"),
                    (ProcessCancelled("Result transfer stopped; native checkpoints are kept"), "the finished result is kept"),
                    (ProcessCancelled("Input preparation stopped; nothing was started"), "no job was created"),
                    (ProcessCancelled("Database building was cancelled; no ready package was published"), "is not added"),
                    (ProcessCancelled("Request was cancelled"), "Stopped"),
                    (ProcessCancelled("Stopped. Press “Start analysis” again"), "Stopped. Press “Start analysis” again")):
                self.assertIn(words, readable_error(error))
            self.assertEqual(history_mode(record), "Greedy, by parts")
        finally:
            i18n.set_language("ru")


class BatchWindowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="MetaPool окно ")
        self.root_dir = Path(self.temp.name).resolve()
        try:
            self.tk_root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display unavailable: {error}")
        self.tk_root.withdraw()
        self.app = MetaPoolApp(self.tk_root, self.root_dir / "project",
                               controller=JobController(self.root_dir / "jobs"), language="ru")

    def tearDown(self):
        self.app._closing = True
        try:
            self.tk_root.destroy()
        except tk.TclError:
            pass
        self.temp.cleanup()

    def test_sample_list_feeds_the_job_spec_and_keeps_pairing_consistent(self):
        app = self.app
        for name in ("a.fq", "b.fq", "c.fq"):
            (self.root_dir / name).write_text("@r\nACGT\n+\nIIII\n", encoding="utf-8")
        app.input1.set(str(self.root_dir / "a.fq"))
        with patch("metapool.gui.app.filedialog.askopenfilename", side_effect=[str(self.root_dir / "b.fq"),
                                                                              str(self.root_dir / "c.fq")]):
            app._add_batch_sample()
            app._add_batch_sample()
        # one table of every sample, sample 1 included.
        self.assertEqual([app.samples_tree.item(i, "values")[0] for i in app.samples_tree.get_children()], ["1", "2", "3"])
        self.assertIn("В пакете образцов: 3", app.batch_info.get())
        app.samples_tree.selection_set("1")
        app._remove_batch_sample()
        self.assertEqual(app._batch_samples, [(str(self.root_dir / "c.fq"), None)])
        app.database.set(str(self.root_dir))
        app.engine.set("test")
        spec = app._spec()
        self.assertEqual([Path(first).name for first, _ in spec.extra_samples], ["c.fq"])
        self.assertEqual(spec.sample_labels, ("a.fq", "c.fq"))
        # Removing sample 1 makes the next sample the first one.
        app.samples_tree.selection_set("0")
        app._remove_batch_sample()
        self.assertEqual((Path(app.input1.get()).name, app._batch_samples), ("c.fq", []))
        app._batch_samples.append((str(self.root_dir / "b.fq"), str(self.root_dir / "a.fq")))
        with self.assertRaisesRegex(ValueError, "одного вида"):
            app._spec()
        # an R2 that is of another sample already: its reads were classified as the mates of this one
        app._set_samples([(str(self.root_dir / "a.fq"), str(self.root_dir / "b.fq"))])
        with patch("metapool.gui.app.filedialog.askopenfilename", side_effect=[str(self.root_dir / "c.fq"), str(self.root_dir / "b.fq")]), \
                patch("metapool.gui.app.messagebox.showerror") as told:
            app._add_batch_sample()
        self.assertIn("Этот файл уже есть в списке", told.call_args.args[1])
        self.assertEqual(len(app._all_samples()), 1)
        app._batch_samples.append((str(self.root_dir / "c.fq"), str(self.root_dir / "b.fq")))      # however it came there
        with self.assertRaisesRegex(ValueError, "Один файл указан дважды: .*b.fq"):
            app._spec()
        app._clear_batch_samples()
        self.assertEqual((app._batch_samples, app.input1.get()), ([], ""))

    def test_a_folder_adds_its_pairs_with_their_common_names(self):
        app = self.app
        folder = self.root_dir / "reads"
        folder.mkdir()
        for name in ("bee_R1.fq", "bee_R2.fq", "fish_R1.fq", "fish_R2.fq", "readme.txt"):
            (folder / name).write_text("@r\nACGT\n+\nIIII\n", encoding="utf-8")
        with patch("metapool.gui.app.filedialog.askdirectory", return_value=str(folder)):
            app._add_folder_samples()
        self.assertEqual([tuple(Path(x).name for x in pair) for pair in app._all_samples()],
                         [("bee_R1.fq", "bee_R2.fq"), ("fish_R1.fq", "fish_R2.fq")])
        self.assertEqual([app.samples_tree.item(i, "values")[1] for i in app.samples_tree.get_children()], ["bee", "fish"])
        app.database.set(str(self.root_dir))
        app.engine.set("test")
        self.assertEqual(app._spec().sample_labels, ("bee", "fish"))

    def test_a_sample_can_be_renamed_in_the_table(self):
        """The name was read only, and the tables and charts of a batch call a sample by it."""
        app = self.app
        files = [str(self.root_dir / name) for name in ("a.fq", "b.fq", "c.fq")]
        for path in files:
            Path(path).write_text("@r\nACGT\n+\nIIII\n", encoding="utf-8")
        app._set_samples([(path, None) for path in files])
        app.database.set(str(self.root_dir))
        app.engine.set("test")

        def names():
            return [app.samples_tree.item(row, "values")[1] for row in app.samples_tree.get_children()]

        def rename(index, text, key="<Return>"):
            with patch.object(app.samples_tree, "bbox", return_value=(10, 10, 100, 20)):     # the window is not shown
                entry = app._rename_sample(index)
            self.assertIsNotNone(entry)
            self.assertEqual(entry.get(), app._sample_label(files[index]))                   # what it is now, to edit
            entry.delete(0, "end")
            entry.insert(0, text)
            press(entry, key)                       # Enter and leaving the entry keep the name, Escape does not
            self.assertIsNone(app._renaming)

        self.assertEqual(names(), ["a.fq", "b.fq", "c.fq"])
        self.assertIn("Дважды щёлкните по имени", app.batch_info.get())
        rename(1, "  Meadow   B ")
        self.assertEqual(names(), ["a.fq", "Meadow B", "c.fq"])
        self.assertEqual(app._spec().sample_labels, ("a.fq", "Meadow B", "c.fq"))
        rename(0, "not kept", key="<Escape>")
        self.assertEqual(names(), ["a.fq", "Meadow B", "c.fq"])
        rename(1, "   ")                                                                     # blank: the file's own name
        self.assertEqual(names(), ["a.fq", "b.fq", "c.fq"])
        rename(0, "same")
        rename(2, "same")                                                                    # told apart at the start
        self.assertEqual(names(), ["same", "b.fq", "same"])
        self.assertEqual(app._spec().sample_labels, ("same", "b.fq", "same (2)"))
        rename(2, "x" * 300, key="<FocusOut>")                                               # a click elsewhere
        self.assertEqual(len(names()[2]), 190)
        # the name goes with its sample: the sample removed and added again has its file's name
        app._set_samples([(files[0], None), (files[2], None)])
        self.assertEqual(names(), ["same", "x" * 190])
        app._set_samples([(files[0], None), (files[1], None)])
        self.assertEqual(names(), ["same", "b.fq"])
        app._set_samples([(files[1], None)])
        app._set_samples([(files[2], None), (files[0], None)])
        self.assertEqual(names(), ["c.fq", "a.fq"])
        # not while an analysis runs, nor for a row that is not there
        app._busy = True
        self.assertIsNone(app._rename_sample(0))
        app._busy = False
        self.assertIsNone(app._rename_sample(5))
        with patch.object(app.samples_tree, "bbox", return_value=""):                         # scrolled out of the table
            self.assertIsNone(app._rename_sample(0))

    def test_a_double_click_on_the_name_and_f2_open_the_entry(self):
        app, tree = self.app, self.app.samples_tree
        files = [str(self.root_dir / name) for name in ("a.fq", "b.fq")]
        app._set_samples([(path, None) for path in files])
        event = SimpleNamespace(x=5, y=5)
        with patch.object(tree, "bbox", return_value=(10, 10, 100, 20)), patch.object(tree, "identify_region", return_value="cell"), \
                patch.object(tree, "identify_row", return_value="1"):
            with patch.object(tree, "identify_column", return_value="#3"):                    # R1, not the name
                self.assertIsNone(app._rename_at_pointer(event))
                self.assertIsNone(app._renaming)
            with patch.object(tree, "identify_column", return_value="#2"):
                self.assertEqual(app._rename_at_pointer(event), "break")
                self.assertEqual(app._renaming[1], files[1])
                app._finish_rename(keep=False)
            tree.selection_set("0")
            press(tree, "<F2>")
            self.assertEqual(app._renaming[1], files[0])
            app._rename_sample(1)                       # a second one closes the first (one at a time)
            self.assertEqual(app._renaming[1], files[1])
            app._finish_rename(keep=False)
        with patch.object(tree, "identify_region", return_value="heading"):
            self.assertIsNone(app._rename_at_pointer(event))
        self.assertIn("_rename_at_pointer", tree.bind("<Double-1>"))                        # the click is wired to it

    def test_mem_ignores_the_grey_greedy_settings(self):
        # a stale value in a field MEM greys out must not block a MEM job
        app = self.app
        (self.root_dir / "a.fq").write_text("@r\nACGT\n+\nIIII\n", encoding="utf-8")
        app.input1.set(str(self.root_dir / "a.fq"))
        app.database.set(str(self.root_dir))
        app.engine.set("test")
        app.mode.set("Greedy")
        app.min_score.set("abc")
        app.evalue.set("-1")
        with self.assertRaisesRegex(ValueError, "Мин. балл Greedy"):
            app._spec()
        app.mode.set("MEM")
        spec = app._spec()
        self.assertEqual((spec.profile.mode, spec.profile.min_score, spec.profile.max_evalue), ("mem", 65, 0.01))
        app.min_length.set("x")  # MEM's own setting is still checked
        with self.assertRaisesRegex(ValueError, "Мин. длина"):
            app._spec()

    def test_english_window_shows_no_russian_text(self):
        import re
        self.tk_root.destroy()
        self.tk_root = tk.Tk()
        self.tk_root.withdraw()
        app = MetaPoolApp(self.tk_root, self.root_dir / "project-en",
                          controller=JobController(self.root_dir / "jobs-en"), language="en")
        cyrillic = re.compile("[А-Яа-яЁё]")
        found = []

        def walk(widget):
            for option in ("text",):
                try:
                    value = str(widget.cget(option))
                except tk.TclError:
                    continue
                if cyrillic.search(value):
                    found.append((widget.winfo_class(), value[:50]))
            if isinstance(widget, ttk.Treeview):
                for column in widget.cget("columns"):
                    if cyrillic.search(widget.heading(column, "text")):
                        found.append(("heading", widget.heading(column, "text")))
            if isinstance(widget, ttk.Notebook):
                for tab in widget.tabs():
                    if cyrillic.search(widget.tab(tab, "text")):
                        found.append(("tab", widget.tab(tab, "text")))
            for child in widget.winfo_children():
                walk(child)
        walk(self.tk_root)
        for variable in (app.status, app.progress_text, app.result_info, app.batch_info, app.setup_summary,
                         app.taxa_page_info, app.history_info, app.mode_info, app.execution, app.export_kind):
            if cyrillic.search(variable.get()):
                found.append(("variable", variable.get()[:50]))
        self.assertEqual(found, [])
        self.assertEqual(app.tabs.tab(app.setup_tab, "text"), "Database & runtime")
        self.assertEqual(app.start_button.cget("text"), "Start analysis")

    def test_show_stays_disabled_while_another_job_runs(self):
        # with Show enabled during job B, a click would repoint
        # B's result to job A's record (A's counts and percentage denominator).
        app = self.app
        first = {"run_id": "20261101-000000-aaaaaaaaaaaa", "state": "completed",
                 "result_path": str(self.root_dir / "first.tsv")}
        app._history = {first["run_id"]: first}
        app.history_tree.insert("", "end", iid=first["run_id"], values=("", "", "", "", ""))
        app.history_tree.selection_set(first["run_id"])
        app._history_selection()
        self.assertTrue(app.show_button.instate(["!disabled"]))
        release = threading.Event()
        app._background(release.wait, "history")
        try:
            self.assertTrue(app.show_button.instate(["disabled"]))
            app._run_id = "20261102-000000-bbbbbbbbbbbb"
            app.show_selected_result()
            self.assertEqual(app._run_id, "20261102-000000-bbbbbbbbbbbb")
        finally:
            release.set()
            app._worker.join(60)

    def test_the_copying_of_a_finished_result_can_be_stopped(self):
        """Gigabytes from Linux the first time; «Stop» was shown and grey."""
        app, run = self.app, {"run_id": "20261101-000000-aaaaaaaaaaaa", "state": "completed"}

        class Copying:
            cached_runs = [run]
            supports_greedy_replay = supports_database_build = True

            def execute(self, run_id, cancel_event=None):
                assert cancel_event.wait(60)
                raise ProcessCancelled("Result transfer stopped; native checkpoints are kept")

            def cancel(self):
                pass
        app._wsl_controller = app.controller = Copying()
        app._history = {run["run_id"]: run}
        app.history_tree.insert("", "end", iid=run["run_id"], values=("", "", "", "", ""))
        app.history_tree.selection_set(run["run_id"])
        app.show_selected_result()
        self.assertTrue(app.cancel_button.instate(["!disabled"]))
        app.cancel()
        app._worker.join(60)
        app._poll()
        self.assertEqual(app.status.get(),
                         i18n.t("Result transfer stopped; the finished result is kept and can be opened again."))
        self.assertFalse(app._failed)

    def test_a_result_takes_counts_from_the_run_that_owns_it(self):
        app = self.app
        older = {"run_id": "20261101-000000-aaaaaaaaaaaa", "state": "completed", "objects": 10, "classified": 9}
        newer = {"run_id": "20261102-000000-bbbbbbbbbbbb", "state": "completed", "objects": 1000, "classified": 7}
        app._history = {older["run_id"]: older, newer["run_id"]: newer}

        class View:
            def result_view(self, path):
                return {"run_id": newer["run_id"], "result_path": str(path)}

        app._wsl_controller = app.controller = View()
        shown = []
        with patch.object(app, "_load_batch_entries", return_value=[]), \
                patch.object(app, "_render_result", side_effect=lambda path, record, **_: shown.append(record)):
            app._show_result(self.root_dir / "classification.tsv", older)
        self.assertEqual((shown[0]["run_id"], shown[0]["objects"], shown[0]["classified"]),
                         (newer["run_id"], 1000, 7))
        # and from its certified result when the state of the job says otherwise: shares above 100 % were shown
        certified = {"objects": 1000, "classified": 80, "unclassified": 920}
        app._wsl_controller = app.controller = SimpleNamespace(
            result_view=lambda path: {"run_id": newer["run_id"], "result_path": str(path), "summary": certified})
        with patch.object(app, "_load_batch_entries", return_value=[]), \
                patch.object(app, "_render_result", side_effect=lambda path, record, **_: shown.append(record)):
            app._show_result(self.root_dir / "classification.tsv", older)
        self.assertEqual({name: shown[1][name] for name in certified}, certified)

    def test_the_mouse_wheel_never_changes_a_setting(self):
        # Tk's TCombobox class binding changes the value of a box the form is scrolled over: the
        # boxes (the level of the taxa, the language) keep theirs, and the mode is two buttons.
        app = self.app
        app.tabs.select(app.result_tab)
        self.tk_root.update()
        for box, variable in ((app.taxa_rank_box, app.taxa_rank), (app.language_box, app.language_choice)):
            self.assertEqual(str(box.cget("state")), "readonly")
            self.assertGreater(len(box.cget("values")), 1)
            before = variable.get()
            for delta in (-120, 120, -120):
                box.event_generate("<MouseWheel>", delta=delta)
                self.tk_root.update()
                self.assertEqual(variable.get(), before)
        self.assertEqual([str(button.cget("value")) for button in app.mode_buttons], ["MEM", "Greedy"])
        before = app.mode.get()
        for button in app.mode_buttons:
            button.event_generate("<MouseWheel>", delta=-120)
        self.tk_root.update()
        self.assertEqual(app.mode.get(), before)
        app.mode_buttons[1].invoke()
        self.assertEqual(app.mode.get(), "Greedy")

    def make_batch_results(self) -> Path:
        results = self.root_dir / "run/results"
        results.mkdir(parents=True)
        nodes = self.root_dir / "nodes.dmp"
        nodes.write_text("1\t|\t1\t|\tno rank\t|\n10\t|\t1\t|\tgenus\t|\n11\t|\t10\t|\tspecies\t|\n"
                         "12\t|\t10\t|\tspecies\t|\n", encoding="utf-8")
        names = self.root_dir / "names.dmp"
        names.write_text("10\t|\tG\t|\t\t|\tscientific name\t|\n11\t|\tS one\t|\t\t|\tscientific name\t|\n"
                         "12\t|\tS two\t|\t\t|\tscientific name\t|\n", encoding="utf-8")
        rows = [(1, "C", 11), (1, "C", 11), (2, "C", 12), (2, "U", 0)]
        with (results / "classification.tsv").open("w", encoding="utf-8") as out, \
                (results / "reads.jsonl").open("w", encoding="utf-8") as meta:
            for ordinal, (sample, status, taxid) in enumerate(rows, 1):
                object_id = f"mp{ordinal:012d}"
                out.write(f"C\t{object_id}\t{taxid}\t30\n" if status == "C" else f"U\t{object_id}\t0\n")
                meta.write(json.dumps({"id": object_id, "ordinal": ordinal, "header1": f"r{ordinal}",
                                       "header2": None, "sample": sample}) + "\n")
        build_report(results / "classification.tsv", results / "reads.jsonl", results / "report",
                     profile_mode="mem", paired=False, names=names, nodes=nodes)
        split_batch(results, sample_objects=[2, 2], labels=["Почва", "Вода"], profile_mode="mem", paired=False,
                    names=names, nodes=nodes, provenance={}, execution_mode="monolithic")
        return results

    def test_the_chosen_folder_gets_the_results_and_a_run_log(self):
        # results saved where the user chose before the run, with a run log.
        import time as clock
        from metapool.core.models import KaijuProfile
        from metapool.runtime.jobs import JobSpec
        app = self.app
        results = self.make_batch_results()
        (results / "summary.json").write_text(json.dumps({"objects": 4, "classified": 3, "unclassified": 1}),
                                              encoding="utf-8")
        # time and memory per stage travel with the results (resources.json).
        (results / "resources.json").write_text(json.dumps({
            "schema_version": 1, "peak_mib": 6144, "peak_share_of_limit": 0.75, "memory_measure": "x",
            "system": {"memory_total_mib": 16384, "cpu_count": 8, "kernel": "6.18.58"},
            "stages": [{"stage": "mem2-pass1", "commands": 3, "seconds": 3725.0, "peak_mib": 6144, "failed": 0}]}),
            encoding="utf-8")
        parent = self.root_dir / "chosen"
        parent.mkdir()
        spec = JobSpec("test", self.root_dir, self.root_dir / "a.fq", profile=KaijuProfile(mode="mem", threads=7),
                       memory_budget_mb=8192, extra_samples=((self.root_dir / "b.fq", None),),
                       sample_labels=("Почва", "Вода"))
        context = {"started": "2026-11-04T10:00:00+05:00", "monotonic": clock.monotonic() - 3725,
                   "computation": "Windows", "samples": [
                       {"number": 1, "label": "Почва", "r1": "a.fq", "r2": None},
                       {"number": 2, "label": "Вода", "r1": "b.fq", "r2": None}]}
        saved = app._save_run_folder(results / "classification.tsv", "run-1", spec, parent, context)
        self.assertEqual(saved.parent, parent)
        self.assertTrue((saved / "krona.html").is_file() or (saved / "batch").is_dir())
        log = json.loads((saved / "run_log.json").read_text(encoding="utf-8"))
        self.assertEqual((log["run_id"], log["search"]["threads"], log["ram_limit_gib"], log["objects"]),
                         ("run-1", 7, 8.0, 4))
        self.assertGreaterEqual(log["duration_seconds"], 3725)
        self.assertNotIn(b"\r\r\n", (saved / "run_log.txt").read_bytes())       # Windows adds its own "\r"
        text = (saved / "run_log.txt").read_text(encoding="utf-8")
        self.assertIn("Длительность: 1:02:", text)
        self.assertIn("Вода", text)
        self.assertIn("Память Linux: 16.0 GiB, процессоров: 8, ядро 6.18.58", text)
        self.assertIn("Пик памяти (Kaiju и координаторы): 6.0 GiB — 75\u00a0% лимита", text)
        self.assertIn("  mem2-pass1: 3 ×, 1:02:05, 6.0 GiB", text)
        # a MEM run log names only what MEM reads (min. score, mismatches, E-value: Greedy)
        self.assertIn("Поиск: MEM, мин. длина 11, SEG да, потоков 7", text)
        self.assertNotIn("E-value", text)
        self.assertEqual(log["resources"]["peak_mib"], 6144)
        self.assertTrue((saved / "raw" / "resources.json").is_file())
        # a turn is taken for saved once run_log.json is there: it comes after everything else, or not at all
        written = Path.write_text

        def full(path, *args, **options):
            if path.name == "run_log.txt":
                raise OSError(28, "No space left on device")
            return written(path, *args, **options)
        another = self.root_dir / "another"
        another.mkdir()
        with patch.object(Path, "write_text", full), self.assertRaises(OSError):
            app._save_run_folder(results / "classification.tsv", "run-1", spec, another, context)
        self.assertEqual(list(another.rglob("*run_log.json*")), [])

    def test_resume_saves_the_folder_where_the_start_chose(self):
        # «Resume» saves the results folder and run log like a start did
        from types import SimpleNamespace
        from metapool.core.models import KaijuProfile
        from metapool.runtime.jobs import JobSpec
        app = self.app
        spec = JobSpec("build-1", "/db/six", "/reads/a.fq", profile=KaijuProfile(mode="greedy", threads=5),
                       memory_budget_mb=220 * 1024, mode="greedy_replay",
                       extra_samples=(("/reads/b.fq", None),), sample_labels=("A", "B"))
        context = {"started": "2026-11-19T01:00:00+05:00", "monotonic": 1.0, "computation": "Linux",
                   "parallel_parts": None, "samples": [{"number": 1, "label": "A", "r1": "a", "r2": None}]}
        app._remember_run("run-7", spec, str(self.root_dir), context)
        recalled = app._recalled_run("run-7")
        self.assertEqual(recalled[0], spec)
        self.assertEqual((recalled[1], recalled[2]["started"]), (str(self.root_dir), context["started"]))
        self.assertNotIn("monotonic", recalled[2])
        self.assertIsNone(app._recalled_run("other"))
        saved, events = [], []
        app._selected_record = lambda: {"run_id": "run-7"}
        app.controller = SimpleNamespace(execute=lambda run_id, cancel_event=None: Path("/results/classification.tsv"))
        app._save_run_folder = lambda path, run_id, spec_, parent, ctx: saved.append((run_id, spec_, parent, ctx)) or parent
        app._send = lambda kind, payload: events.append(kind)
        app._background = lambda action, kind, **kwargs: action()
        app.resume()
        self.assertEqual([(run_id, spec_, parent) for run_id, spec_, parent, _ in saved], [("run-7", spec, self.root_dir)])
        self.assertTrue(saved[0][3]["resumed"])
        self.assertEqual(events, ["saved"])
        app._selected_record = lambda: {"run_id": "run-from-cli"}  # no remembered start: nothing to save into
        saved.clear()
        app.resume()
        self.assertEqual((saved, events[-1]), ([], "not_saved"))

    def test_a_saved_comparison_replaces_only_the_file_agreed_to(self):
        folder = self.root_dir / "saved"
        folder.mkdir()
        (folder / "mine.json").write_text("the user's own", encoding="utf-8")
        report = {"equal": True, "run_id": "20260101-000000-000000000000"}
        self.app.comparison_text = lambda *_: "words"
        with patch("metapool.gui.app.messagebox.askyesno", return_value=True), \
                patch("metapool.gui.app.filedialog.asksaveasfilename", return_value=str(folder / "mine.txt")):
            self.app._show_comparison(report)
        self.assertEqual((folder / "mine.json").read_text(encoding="utf-8"), "the user's own")
        self.assertEqual((folder / "mine.txt").read_text(encoding="utf-8"), "words")
        self.assertEqual(json.loads((folder / "mine.txt.json").read_text(encoding="utf-8")), report)

    def test_nothing_is_saved_over_a_result(self):
        """A turn kept only in its folder has no other copy; the reads were written over its table of taxa."""
        from metapool.gui.app import export_result
        source = self.root_dir / "reads.tsv"
        source.write_text("reads", encoding="utf-8")
        saved = self.root_dir / "saved"
        for certificate, theirs in (("saved/raw/completion.json", ("report/taxa.tsv", "raw/classification.tsv", "krona.html", "run_log.txt")),
                                    ("job/completion.json", ("samples/01_x/report/ranks/genus.tsv", "classification.tsv"))):
            certificate = self.root_dir / certificate
            for inside in theirs:
                file = self.root_dir / certificate.relative_to(self.root_dir).parts[0] / inside
                for one in (certificate, file):
                    one.parent.mkdir(parents=True, exist_ok=True)
                    one.write_text("certified", encoding="utf-8")
                with self.subTest(inside), self.assertRaisesRegex(ValueError, "относится к результатам анализа"):
                    export_result(source, file)
                self.assertEqual(file.read_text(encoding="utf-8"), "certified")
        for mine in (self.root_dir / "old.tsv", saved / "my table.tsv"):        # an earlier export is replaced, as agreed to
            source.write_text("reads", encoding="utf-8")
            export_result(source, mine)
            source.write_text("more reads", encoding="utf-8")
            export_result(source, mine)
            self.assertEqual(mine.read_text(encoding="utf-8"), "more reads")

    def test_a_sample_index_the_results_do_not_pin_is_not_read(self):
        app = self.app
        results = self.make_batch_results()      # its batch/samples.json is there, of another analysis
        report = results / "report"
        record = {"run_id": "run-1", "results_root": str(results), "report_path": str(report),
                  "objects_tsv": str(report / "objects.tsv"), "html_report": str(report / "report.html"),
                  "objects": 4, "classified": 3, "unclassified": 1, "spec": {"mode": "monolithic"},
                  "batch_samples": None}         # the client: this job's certificate pins no such file
        app.show_result(report / "objects.tsv", record)
        self.assertEqual(app._batch_entries, [])
        self.assertEqual(list(app.sample_box.cget("values")), [i18n.t(ALL_SAMPLES)])
        self.assertEqual(str(app.sample_box.cget("state")), "disabled")

    def test_results_switch_between_batch_samples_and_export_comparison(self):
        app = self.app
        results = self.make_batch_results()
        report = results / "report"
        record = {"run_id": "run-1", "results_root": str(results), "report_path": str(report),
                  "objects_tsv": str(report / "objects.tsv"), "html_report": str(report / "report.html"),
                  "objects": 4, "classified": 3, "unclassified": 1, "spec": {"mode": "monolithic"}}
        app.show_result(report / "objects.tsv", record)
        self.assertEqual(list(app.sample_box.cget("values")), [i18n.t(ALL_SAMPLES), "01 — Почва", "02 — Вода"])
        names = lambda: [app.taxa_tree.item(i, "text") for i in app.taxa_tree.get_children()]
        self.assertEqual(names(), ["S one", "S two"])
        app.result_sample.set("02 — Вода")
        app._select_result_sample()
        self.assertEqual(names(), ["S two"])
        self.assertIn("Образец «Вода»", app.result_info.get())
        self.assertEqual(len(app.result_tree.get_children()), 2)
        self.assertEqual(app._results_root(), results)
        app._background = lambda action, kind: action()
        target = self.root_dir / "compare.tsv"
        app.export_kind.set(i18n.t(BATCH_EXPORT))
        with patch("metapool.gui.app.filedialog.asksaveasfilename", return_value=str(target)):
            app.export()
        header = target.read_text(encoding="utf-8").splitlines()[0].split("\t")
        self.assertEqual(header[3:5], ["Почва", "Вода"])
        # The reads tab shows the taxon name from the objects table.
        taxa_shown = [app.result_tree.set(item, "taxon") for item in app.result_tree.get_children()]
        self.assertIn("S two", taxa_shown)
        nothing = [app.result_tree.item(item, "values") for item in app.result_tree.get_children() if app.result_tree.set(item, "taxid") == "—"]
        self.assertEqual({(row[1], row[3]) for row in nothing}, {("Не классифицировано", "—")})
        self.assertNotIn("name2", app.result_tree["displaycolumns"])        # single reads
        app.result_sample.set(i18n.t(ALL_SAMPLES))
        app._select_result_sample()
        self.assertEqual(names(), ["S one", "S two"])
        entry = next(item for item in app._batch_entries if item["number"] == 2)
        (results / entry["folder"] / "report" / "objects.tsv").unlink()
        app.result_sample.set("02 — Вода")
        with self.assertRaises(OSError):
            app._select_result_sample()         # half of the page was of this sample and half of the one before
        self.assertEqual((names(), app._view_result, app.export_button.instate(["disabled"])), ([], None, True))
        app._clear_result("x")
        self.assertTrue(app.sample_box.instate(["disabled"]))

    def test_the_note_of_a_batch_s_chart_says_whose_counts_it_gives(self):
        """That chart holds every sample and shows one at a time; a sample of it has a chart of its own."""
        app, results = self.app, self.make_batch_results()
        report, charts = results / "report", [results / "batch/krona.html"]
        run_id = "20261223-120000-abc"
        record = {"run_id": run_id, "results_root": str(results), "report_path": str(report),
                  "objects_tsv": str(report / "objects.tsv"), "krona_html": str(charts[0]),
                  "objects": 4, "classified": 3, "unclassified": 1,
                  "spec": {"mode": "mem_replay", "profile": {"mode": "mem"}, "sample_labels": ["Почва", "Вода"],
                           "database_root": "/home/metapool/databases/viruses_p3"}}
        app.show_result(report / "objects.tsv", record)
        charts += [results / entry["folder"] / "kaiju/krona.html" for entry in app._batch_entries]
        for number, chart in enumerate(charts):
            chart.parent.mkdir(exist_ok=True)
            chart.write_text(f"<html><body>chart {number}</body></html>", encoding="utf-8")

        def opened(choice: str) -> tuple[list[str], str]:
            """The lines of the note, and the page that the browser gets."""
            app.result_sample.set(choice)
            app._select_result_sample()
            with patch("metapool.gui.app.open_path") as browser:
                app._open_krona()
            return app._krona_note().splitlines(), Path(browser.call_args[0][0]).read_text(encoding="utf-8")

        one_at_a_time = "Диаграмма показывает по одному образцу: выберите его в списке слева вверху."
        whole = "Все образцы пакета вместе. Объектов: 4; классифицировано: 3; не классифицировано: 1."
        note, page = opened(i18n.t(ALL_SAMPLES))
        self.assertTrue(note[0].startswith("2026-12-23 12:00, MEM"), note)
        self.assertTrue(note[0].endswith(f"{run_id}, viruses_p3"), note)
        self.assertEqual(note[1:], [whole, one_at_a_time])
        self.assertIn("chart 0", page)
        self.assertIn(whole, page)
        note, page = opened("02 — Вода")
        self.assertTrue(note[0].startswith("Вода, 2026-12-23 12:00, MEM"), note)
        self.assertEqual(note[1:], ["Объектов: 2; классифицировано: 1; не классифицировано: 1."])
        self.assertIn("chart 2", page)
        charts[2].unlink()                        # no chart of its own: the batch's opens, and the note is the batch's
        note, page = opened("02 — Вода")
        self.assertTrue(note[0].startswith("2026-12-23 12:00, MEM"), note)
        self.assertEqual(note[1:], [whole, one_at_a_time])
        self.assertIn("chart 0", page)

    def test_a_job_of_one_sample_has_the_name_the_user_knows(self):
        """Linux's own copy of the reads is «input.gz»; the comparison and the chart's note named it so."""
        from metapool.core.models import KaijuProfile
        from metapool.runtime.jobs import JobSpec
        app, copy = self.app, "/home/metapool/metapool-wsl-runtime-v17/imports/0f3a/input.gz"
        started, unknown = "20261223-120000-aaaa", "20261223-130000-bbbb"
        app._remember_run(started, JobSpec(engine_build_id="e", database_root="d", input1="C:/reads/a_R1.fq.gz",
                                           input2="C:/reads/a_R2.fq.gz", profile=KaijuProfile()), "",
                          {"samples": [{"number": 1, "label": "Улей 7", "r1": "C:/reads/a_R1.fq.gz", "r2": None}]})
        self.assertEqual(app._run_labels({"run_id": started, "spec": {"input1": copy}}), ["Улей 7"])
        self.assertEqual(app._run_labels({"run_id": unknown, "spec": {"input1": copy}}), [unknown])
        self.assertEqual(app._run_labels({"run_id": unknown, "spec": {"input1": "C:\\reads\\b.fq"}}), ["b.fq"])
        self.assertEqual(app._run_labels({"run_id": started, "spec": {"input1": copy, "sample_labels": ["А", "Б"]}}),
                         ["А", "Б"])
        self.assertEqual(app._run_labels({}), [""])
        app._history = {run_id: {"run_id": run_id, "state": "completed", "spec": {"input1": copy}}
                        for run_id in (started, unknown)}
        self.assertEqual(app._comparison_rows(), [(unknown, 1, unknown), (started, 1, "Улей 7")])
        app._run_memory(started).write_text('{"spec": {}, "context": {"samples": 5}}', encoding="utf-8")   # damaged
        self.assertEqual(app._run_labels({"run_id": started, "spec": {"input1": copy}}), [started])

    def test_a_closed_result_leaves_no_lineage_under_the_table(self):
        app, results = self.app, self.make_batch_results()
        app.show_result(results / "report/objects.tsv",
                        {"run_id": "run-1", "report_path": str(results / "report"), "objects": 4, "classified": 3,
                         "unclassified": 1, "spec": {}})
        app.taxa_tree.selection_set(app.taxa_tree.get_children()[0])
        app._taxa_selected()
        self.assertIn("S one", app.taxa_lineage.get())
        app._clear_result("x")
        self.assertEqual(app.taxa_lineage.get(), "")

    def test_linux_build_and_order_follow_database_and_mode(self):
        from types import SimpleNamespace
        from metapool.gui.app import auto_build
        upstream, mem, greedy = ("1.10.3-upstream-linux-ubuntu24-v1", "1.10.3-mem-lengths-v1-linux-ubuntu24-v1",
                                 "1.10.3-greedy-frontier-v3-linux-ubuntu24-v1")
        engines = {upstream: {}, mem: {"patchset": "global-search-mem-lengths-v1"},
                   greedy: {"patchset": "global-search-greedy-frontier-v3"}}
        pinned = {"upstream": upstream, "greedy": greedy}
        app = self.app
        app.controller = app._wsl_controller = SimpleNamespace(
            pinned_builds=pinned, supports_greedy_replay=True, supports_database_build=True)
        app._wsl_catalog = {"engines": engines, "databases": {
            "/db/one": {"db_id": "one", "parts": [{}]}, "/db/three": {"db_id": "three", "parts": [{}, {}, {}]}}}
        expected = {("/db/one", "MEM"): (upstream, "Монолитная база"),
                    ("/db/one", "Greedy"): (upstream, "Монолитная база"),
                    ("/db/three", "MEM"): (mem, "MEM: все части (проверяемый replay)"),
                    ("/db/three", "Greedy"): (greedy, "Greedy: все части (проверяемый frontier)")}
        from metapool.gui.app import method_label
        for (database, mode), (build, order) in expected.items():
            with self.subTest(database=database, mode=mode):
                # the method suits the database (one part: the whole index)
                app.method.set(method_label("whole" if database == "/db/one" else "parts"))
                app.database.set(database)
                app.mode.set(mode)
                self.assertEqual((app.engine.get(), app.execution.get()), (build, order))
        app._set_busy(False)
        self.assertTrue(app.engine_box.instate(["disabled"]))
        self.assertTrue(app.execution_box.instate(["disabled"]))
        with self.assertRaisesRegex(ValueError, "нет сборки Kaiju"):
            auto_build({upstream: {}}, 3, "greedy", {"upstream": upstream})
        # Developer mode keeps the manual choice.
        app.developer = True
        app.engine.set(upstream)
        app.database.set("/db/one")
        app.mode.set("Greedy")
        app._set_busy(False)
        self.assertEqual(app.engine.get(), upstream)
        self.assertFalse(app.engine_box.instate(["disabled"]))

    def test_groups_tab_lists_groups_and_their_taxa(self):
        from test_groups import ASSIGNMENTS, make_report
        work = self.root_dir / "groups"
        work.mkdir()
        report = make_report(work, ASSIGNMENTS)
        record = {"run_id": "run-g", "report_path": str(report), "objects_tsv": str(report / "objects.tsv"),
                  "objects": 11, "classified": 9, "unclassified": 2, "spec": {"mode": "monolithic"}}
        app = self.app
        app.show_result(report / "objects.tsv", record)
        rows = {iid: (app.groups_tree.item(iid, "text"), *app.groups_tree.item(iid, "values")) for iid in app.groups_tree.get_children()}
        self.assertEqual(list(rows), ["bacteria", "archaea", "fungi", "eukaryotes", "viruses", "other",
                                      "unclassified"])
        self.assertEqual(rows["bacteria"][:4], ("Бактерии", "27,27\u00a0%", "3", "33,33\u00a0%"))
        self.assertEqual(rows["unclassified"][3:], ("—", "—"))
        self.assertEqual(max(int(values[2]) for values in rows.values()), 3)
        # the share of all, as a bar
        self.assertEqual({iid: bar_of(app.groups_tree, iid) for iid in rows}, {iid: round(int(values[2]) / 3 * longest_bar()) for iid, values in rows.items()})
        app.groups_tree.selection_set("fungi")
        app._show_group_taxa()
        tree = app.group_taxa_tree
        self.assertEqual([(tree.item(i, "text"), tree.set(i, "objects"), bar_of(tree, i)) for i in tree.get_children()],
                         [("Saccharomyces cerevisiae", "2", longest_bar()), ("Fungi", "1", round(longest_bar() / 2))])
        self.assertIn("Группа «Грибы»: таксонов 2", app.groups_info.get())
        app._clear_result("x")
        self.assertEqual(app.groups_tree.get_children(), ())


if __name__ == "__main__":
    unittest.main()
