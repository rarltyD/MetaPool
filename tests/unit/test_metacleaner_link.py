"""MetaPool and MetaCleaner together: one language, one results folder, «From MetaCleaner», Krona."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import no_boxes  # noqa: F401  (a message box nobody expects fails the test)
import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)
from metapool.cleaner import RESULTS, results_folder
from metapool.cleaner.provenance import cleaning_folders, find_cleaning
from metapool.gui import i18n
from metapool.results.krona_note import NOTE_ID, cleaning_totals, krona_with_note


def write_cleaned(root: Path, name: str, label: str, paired: bool, finished: str, records=10, removed=3) -> Path:
    """A per-sample folder as `metacleaner clean --per-sample` writes it."""
    folder = root / name
    folder.mkdir(parents=True)
    files = [f"{label}_R1.clean.fq.gz", f"{label}_R2.clean.fq.gz"] if paired else [f"{label}.clean.fq.gz"]
    outputs = []
    for file in files + ([f"{label}.host.fq.gz"] if not paired else []):
        data = (file * 3).encode()
        (folder / file).write_bytes(data)
        outputs.append({"file": file, "sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)})
    report = {"program": "MetaCleaner", "version": "1.0", "finished_utc": finished,
              "host": {"id": "bee", "organism": "Apis mellifera", "accession": "GCF_003254395.2", "kept": "x"},
              "samples": [{"label": label, "paired": paired, "records": records, "removed": removed,
                           "kept": records - removed, "outputs": outputs}]}
    (folder / "cleaning.json").write_text(json.dumps(report), encoding="utf-8")
    return folder


class ResultsFolderTests(unittest.TestCase):
    def test_every_cleaned_sample_folder_is_listed_newest_first_with_its_clean_files_only(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / RESULTS
            write_cleaned(root, "S1_20261122-100000", "S1", False, "2026-11-22T10:00:00")
            write_cleaned(root, "P1_20261122-110000", "P1", True, "2026-11-22T11:00:00", records=8, removed=8)
            (root / "not-metacleaner").mkdir()
            (root / ".S2.cleaning-1234").mkdir()  # an unfinished cleaning
            broken = write_cleaned(root, "S3_20261122-120000", "S3", False, "2026-11-22T12:00:00")
            (broken / "S3.clean.fq.gz").unlink()  # its cleaned file is gone
            found = cleaning_folders(root)
            self.assertEqual([item["label"] for item in found], ["P1", "S1"])
            self.assertEqual([Path(f).name for f in found[0]["files"]], ["P1_R1.clean.fq.gz", "P1_R2.clean.fq.gz"])
            self.assertEqual([Path(f).name for f in found[1]["files"]], ["S1.clean.fq.gz"])  # not the .host. file
            self.assertEqual((found[1]["records"], found[1]["removed"], found[1]["kept"]), (10, 3, 7))
            # what MetaPool then checks by SHA-256 when the analysis starts
            self.assertEqual(find_cleaning(*found[0]["files"])["removed"], 8)
            self.assertEqual(cleaning_folders(Path(temp) / "missing"), [])

    def test_the_results_folder_is_inside_the_metapool_folder(self):
        self.assertEqual(results_folder(Path("C:/MetaPool")), Path("C:/MetaPool") / "MetaCleaner-results")


class KronaNoteTests(unittest.TestCase):
    def test_totals_need_every_sample_involved_to_be_cleaned(self):
        a = {"records_before": 10, "removed": 4, "kept": 6, "paired": True}
        b = {"records_before": 5, "removed": 1, "kept": 4, "paired": True}
        self.assertEqual(cleaning_totals([a, b], None), {"before": 15, "removed": 5, "kept": 10, "trimmed": 0, "paired": True})
        self.assertEqual(cleaning_totals([a, b], 2)["removed"], 1)
        self.assertIsNone(cleaning_totals([a, None], None))
        self.assertEqual(cleaning_totals([a, None], 1)["before"], 10)
        self.assertIsNone(cleaning_totals([a, None], 2))
        self.assertIsNone(cleaning_totals(None, None))

    def test_the_copy_has_the_note_and_the_chart_is_unchanged(self):
        with tempfile.TemporaryDirectory() as temp:
            chart = Path(temp) / "krona.html"
            chart.write_text("<html><body><div id='krona'>chart</div></body></html>", encoding="utf-8")
            before = chart.read_bytes()
            copy = krona_with_note(chart, Path(temp) / "work" / "k.html", "Removed <3> of 10")
            text = copy.read_text(encoding="utf-8")
            self.assertEqual(chart.read_bytes(), before)
            self.assertIn(NOTE_ID, text)
            self.assertIn("Removed &lt;3&gt; of 10", text)  # plain text, never markup
            self.assertLess(text.index(NOTE_ID), text.index("</body>"))
            # «İ» is longer in small letters, and the note was then put into the middle of a tag
            chart.write_text("<html><body><div id='krona'>" + "İ" * 9 + "</div></body></html>", encoding="utf-8")
            text = krona_with_note(chart, Path(temp) / "work" / "k.html", "Removed").read_text(encoding="utf-8")
            self.assertTrue(text.startswith("<html><body><div id='krona'>" + "İ" * 9 + "</div><style>"))
            self.assertTrue(text.endswith("</script></body></html>"))


class WindowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="MetaPool связь ")
        self.root_dir = Path(self.temp.name).resolve()
        try:
            self.tk_root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display unavailable: {error}")
        self.tk_root.withdraw()

    def tearDown(self):
        try:
            self.tk_root.destroy()
        except tk.TclError:
            pass
        i18n.set_language("ru")
        self.temp.cleanup()

    def cleaner(self, language="ru"):
        from metapool.cleaner.gui import CleanerApp
        linux = MagicMock()
        linux.config = {"distribution": "MetaPool-Ubuntu-24.04"}
        linux.start.return_value.stderr.read.return_value = b""     # the window reads it in a thread of its own
        return CleanerApp(self.tk_root, self.root_dir, language=language, linux=linux), linux

    def test_metacleaner_saves_to_the_one_folder_and_cleans_per_sample(self):
        with patch("metapool.cleaner.gui.CleanerApp.refresh_hosts"):
            app, linux = self.cleaner()
        self.assertEqual(app.out_folder, self.root_dir / "MetaCleaner-results")
        app._received("hosts", [{"id": name, "organism": organism, "accession": "GCF_003254395.2", "letters": 5, "kept": "x"}
                                for name, organism in (("cerana", "Apis cerana"), ("bee", "Apis mellifera"))])
        self.assertEqual((app.host_id, app.host_box.current(), app.host_tree.selection()), ("cerana", 0, ("0",)))
        app.host_tree.selection_set("1")                    # chosen on the page of the hosts too
        self.tk_root.update()
        self.assertEqual((app.host_id, app.host_box.get()), ("bee", "Apis mellifera (GCF_003254395.2), bee"))
        app.samples = [("S1", str(self.root_dir / "S1.fq"), None)]
        with patch("metapool.cleaner.gui.linux_form", side_effect=lambda path: Path(path).as_posix()):
            app.start_cleaning()
        arguments = linux.start.call_args.args
        self.assertEqual(arguments[arguments.index("--out") + 1], (self.root_dir / "MetaCleaner-results").as_posix())
        self.assertEqual(arguments[arguments.index("--host") + 1], "bee")
        self.assertIn("--per-sample", arguments)
        self.assertTrue((self.root_dir / "MetaCleaner-results").is_dir())
        self.assertFalse(any((self.root_dir / "MetaCleaner-results").iterdir()))  # the samples table lives in work/
        tables = lambda: list((self.root_dir / "work").glob(".metacleaner-samples-*"))  # noqa: E731
        self.assertEqual(len(tables()), 1)
        app.process = None
        with patch.object(app.root, "destroy"):
            app.close()
        self.assertEqual(tables(), [])                      # closed before the command has ended

    def test_two_windows_in_one_second_do_not_share_their_samples(self):
        with patch("metapool.cleaner.gui.CleanerApp.refresh_hosts"):
            app, linux = self.cleaner()
        app._received("hosts", [{"id": "bee", "organism": "Apis mellifera", "accession": "GCF_003254395.2", "letters": 5, "kept": "x"}])
        tables = []
        with patch("metapool.cleaner.gui.linux_form", side_effect=lambda path: Path(path).as_posix()):
            for name in ("mine", "theirs"):
                app.samples, app.process = [(name, str(self.root_dir / f"{name}.fq"), None)], None
                app.start_cleaning()
                arguments = linux.start.call_args.args
                tables.append(Path(arguments[arguments.index("--samples") + 1]))
        app.process = None
        self.assertEqual([table.read_text(encoding="utf-8-sig").split("\t")[0] for table in tables], ["mine", "theirs"])

    def test_a_sample_whose_name_begins_with_a_remark_mark_is_cleaned_too(self):
        from metapool.cli import read_samples
        with patch("metapool.cleaner.gui.CleanerApp.refresh_hosts"):
            app, linux = self.cleaner()
        app._received("hosts", [{"id": "bee", "organism": "Apis mellifera", "accession": "GCF_003254395.2", "letters": 5, "kept": "x"}])
        for name in ("#1 почва.fq", "S2.fq"):
            (self.root_dir / name).write_text("@r\nA\n+\nI\n", encoding="ascii")
        app.samples = [("#1 почва", str(self.root_dir / "#1 почва.fq"), None), ("S2", str(self.root_dir / "S2.fq"), None)]
        with patch("metapool.cleaner.gui.linux_form", side_effect=lambda path: Path(path).as_posix()):
            app.start_cleaning()
        arguments = linux.start.call_args.args
        table = Path(arguments[arguments.index("--samples") + 1])
        with patch("metapool.cli.linux_path", side_effect=Path):     # the reader is Linux's; here its own paths
            samples, labels = read_samples(SimpleNamespace(samples=str(table), reads=None, mates=None))
        self.assertEqual(labels, ["#1 почва", "S2"])        # both of them, under the names the user gave
        self.assertEqual([path.name for path, _ in samples], ["#1 почва.fq", "S2.fq"])

    def test_a_pair_is_named_without_the_mark_of_its_mate(self):
        with patch("metapool.cleaner.gui.CleanerApp.refresh_hosts"):
            app, _ = self.cleaner()
        for files, name in ((("S1_R1.fq.gz", "S1_R2.fq.gz"), "S1"), (("S2_1.fq", "S2_2.fq"), "S2"), (("a.fq", "b.fq"), "a")):
            with self.subTest(files), patch("metapool.cleaner.gui.filedialog.askopenfilename", side_effect=files), \
                    patch("metapool.cleaner.gui.messagebox.askyesno", return_value=True):
                app.add_sample()
                self.assertEqual(app.samples[-1], (name, *files))

    def test_a_folder_leaves_no_file_out_without_a_word(self):
        """Of a folder with pairs and single files the single ones were left out, and a folder added twice was cleaned twice."""
        with patch("metapool.cleaner.gui.CleanerApp.refresh_hosts"):
            app, _ = self.cleaner("en")
        for name in ("A_R1.fq", "A_R2.fq", "B.fq"):
            (self.root_dir / name).write_text("@r\nA\n+\nI\n", encoding="ascii")
        folder = patch("metapool.cleaner.gui.filedialog.askdirectory", return_value=str(self.root_dir))
        for pairs, names in ((True, ["A"]), (False, ["B"])):
            app.samples = []
            with self.subTest(pairs=pairs), folder, patch("metapool.cleaner.gui.messagebox.askyesno", return_value=pairs) as asked:
                app.add_folder()
                app.add_folder()
            self.assertIn("Found R1/R2 pairs: 1, single files: 1.", asked.call_args.args[1])
            self.assertEqual([name for name, *_ in app.samples], names)
        with folder, patch("metapool.cleaner.gui.messagebox.askyesno", return_value=True), \
                patch("metapool.cleaner.gui.messagebox.showinfo") as told:      # single files are in the list
            app.add_folder()
        self.assertIn("All samples of one cleaning are of one kind", told.call_args.args[1])
        self.assertEqual(len(app.samples), 1)

    def test_one_file_is_not_taken_twice(self):
        with patch("metapool.cleaner.gui.CleanerApp.refresh_hosts"):
            app, _ = self.cleaner("en")
        app.samples = [("S1", "S1_R1.fq", "S1_R2.fq")]
        for files in (("a.fq", "a.fq"), ("a.fq", "S1_R2.fq")):
            with self.subTest(files), patch("metapool.cleaner.gui.filedialog.askopenfilename", side_effect=files), \
                    patch("metapool.cleaner.gui.messagebox.askyesno", return_value=True), \
                    patch("metapool.cleaner.gui.messagebox.showinfo") as told:
                app.add_sample()
            self.assertIn("already in the list, or was chosen as both", told.call_args.args[1])
            self.assertEqual(len(app.samples), 1)

    def test_what_a_fasta_holds_is_said_of_that_file_only(self):
        """The answer about the first of two large files came after that about the second and took its place."""
        with patch("metapool.cleaner.gui.CleanerApp.refresh_hosts"):
            app, linux = self.cleaner("en")
        app.host_dialog()
        dialog = [window for window in self.tk_root.winfo_children() if isinstance(window, tk.Toplevel)][-1]
        frame = dialog.winfo_children()[0]
        file = next(child for child in frame.winfo_children() if child.winfo_class() == "TEntry")
        check = next(button for button in frame.winfo_children()[-1].winfo_children() if button.cget("text") == "Check FASTA")
        summary = next(child for child in frame.winfo_children() if str(child.cget("style")) == "Muted.TLabel")
        works, answers = [], {"one.fa": 1, "two.fa": 2}
        linux.run_json.side_effect = lambda _command, fasta, *_: {
            "kinds": {"chromosome": {"sequences": answers[fasta]}}, "sequences": answers[fasta], "kept_sequences": 1, "kept_letters": 5,
            "index_memory_mb": 1024, "warnings": []}
        with patch.object(app, "_later", lambda kind, work: works.append((kind, work))):
            for name in answers:
                file.delete(0, "end")
                file.insert(0, name)
                check.invoke()
        text = lambda: str(summary.getvar(str(summary.cget("textvariable"))))  # noqa: E731
        for kind, work in reversed(works):              # the second file is read first
            app._received(kind, work())
            self.assertIn("Sequences: 2 ", text())
        file.insert("end", "x")                         # another file is meant now
        self.assertIn("By default the index holds", text())
        linux.run_json.side_effect = RuntimeError("no such file")
        with patch.object(app, "_later", lambda kind, work: app._received(kind, work())):
            check.invoke()
        self.assertEqual(text(), "no such file")
        dialog.destroy()

    def test_the_id_of_a_host_follows_what_is_typed_until_the_user_gives_one(self):
        """It was made of the first letter of the assembly and stayed so."""
        with patch("metapool.cleaner.gui.CleanerApp.refresh_hosts"):
            app, _ = self.cleaner()
        app.host_dialog()
        dialog = [window for window in self.tk_root.winfo_children() if isinstance(window, tk.Toplevel)][-1]
        frame = dialog.winfo_children()[0]
        _, organism, accession, name = [child for child in frame.winfo_children() if child.winfo_class() == "TEntry"][:4]

        def typed(entry, text):
            for letter in text:
                entry.insert("end", letter)
        typed(organism, "Apis mellifera")
        self.assertEqual(name.get(), "apis_mellifera")
        typed(accession, "GCF_003254395.2")
        self.assertEqual(name.get(), "apis_mellifera_GCF_003254395.2")
        name.delete(0, "end")
        typed(name, "bee")
        typed(organism, " ligustica")
        self.assertEqual(name.get(), "bee")
        for entry in (organism, accession, name):
            entry.delete(0, "end")
        typed(organism, "пчела medo")       # only what a name may have
        self.assertEqual(name.get(), "medo")
        dialog.destroy()

    def test_a_command_that_does_not_start_leaves_the_window_ready_and_two_never_run_at_once(self):
        with patch("metapool.cleaner.gui.CleanerApp.refresh_hosts"):
            app, linux = self.cleaner("en")
        linux.start.side_effect = FileNotFoundError("wsl.exe")
        app._run(["clean"], "Cleaning…", kind="clean")
        self.assertIsNone(app.process)
        self.assertIn("wsl.exe", app.status.get())
        self.assertTrue(app.start_button.instate(["!disabled"]) and app.stop_button.instate(["disabled"]))
        linux.start.side_effect, app.process = None, MagicMock()
        running = app.process
        app._run(["host-build"], "Building…", kind="host")
        self.assertIs(app.process, running)
        self.assertEqual(linux.start.call_count, 1)
        app.process = None

    def test_a_language_chosen_in_metacleaner_is_saved_for_both_and_applies_at_once(self):
        with patch("metapool.cleaner.gui.CleanerApp.refresh_hosts"):
            app, _ = self.cleaner("ru")
        app.samples = [("S1", "a.fq", None)]
        app._show_samples()
        app.language_choice.set(i18n.LANGUAGES["en"])
        app.change_language()
        self.assertEqual(i18n.language(), "en")
        self.assertEqual(i18n.load_preference(self.root_dir), "en")
        self.assertEqual(self.tk_root.title(), "MetaCleaner — host read removal")
        self.assertEqual(len(app.sample_tree.get_children()), 1)  # the samples stay

    def test_metacleaner_opens_in_the_language_metapool_shows(self):
        from metapool.cleaner.gui import start_language
        i18n.save_preference(self.root_dir, "de")
        with patch.dict(os.environ, {"METAPOOL_LANGUAGE": "ja"}):
            self.assertEqual(start_language(self.root_dir), "ja")
        with patch.dict(os.environ, {"METAPOOL_LANGUAGE": "xx"}):
            self.assertEqual(start_language(self.root_dir), "de")
        from metapool.gui.app import MetaPoolApp
        from metapool.runtime.jobs import JobController
        app = MetaPoolApp(self.tk_root, self.root_dir / "project", controller=JobController(self.root_dir / "jobs"),
                          language="ko")
        app._closing = True
        with patch("metapool.gui.start.subprocess.Popen") as popen:
            app.shell.links["MetaCleaner"].invoke()
        self.assertEqual(popen.call_args.kwargs["env"]["METAPOOL_LANGUAGE"], "ko")
        self.assertEqual(popen.call_args.args[0][-1], str(self.root_dir / "project" / "MetaCleaner.pyw"))

    def test_the_window_says_that_a_finished_sample_waits_for_another_program(self):
        with patch("metapool.cleaner.gui.CleanerApp.refresh_hosts"):
            app, _ = self.cleaner("de")
        app._progress({"event": "sample", "number": 1, "total": 2, "label": "S1"})
        app._progress({"event": "held", "text": "in English, for the command line"})
        self.assertEqual(app.status.get(), i18n.t("Another program holds a file of the results (OneDrive, an antivirus). Waiting…"))
        self.assertNotIn("Another", app.status.get())
        self.assertFalse(app._failed)

    def test_what_was_cleaned_is_listed_the_newest_first(self):
        write_cleaned(self.root_dir / RESULTS, "A_20261122-100000", "A", False, "2026-11-22T10:00:00")
        write_cleaned(self.root_dir / RESULTS, "P_20261122-120000", "P", True, "2026-11-22T12:00:00")
        with patch("metapool.cleaner.gui.CleanerApp.refresh_hosts"):
            app, _ = self.cleaner("en")
        until = time.monotonic() + 20
        while not app.cleaned and time.monotonic() < until:
            self.tk_root.update()
        rows = [app.result_tree.item(row, "values") for row in app.result_tree.get_children()]
        self.assertEqual([row[:2] for row in rows], [("P", "paired"), ("A", "single")])
        self.assertEqual(app.cleaned_empty.winfo_manager(), "")
        app.language_choice.set(i18n.LANGUAGES["ru"])
        app.change_language()                               # the list is there in the other language too
        self.assertEqual([app.result_tree.item(row, "values")[0] for row in app.result_tree.get_children()], ["P", "A"])

    def test_from_metacleaner_adds_the_ticked_folders_as_samples(self):
        from metapool.gui.app import MetaPoolApp
        from metapool.runtime.jobs import JobController
        project = self.root_dir / "project"
        app = MetaPoolApp(self.tk_root, project, controller=JobController(self.root_dir / "jobs"), language="ru")
        app._closing = True
        root = project / RESULTS
        write_cleaned(root, "A_20261122-100000", "A", False, "2026-11-22T10:00:00")
        write_cleaned(root, "B_20261122-110000", "B", False, "2026-11-22T11:00:00")
        write_cleaned(root, "P_20261122-120000", "P", True, "2026-11-22T12:00:00")
        app._add_metacleaner_samples()
        form = app._metacleaner_dialog
        rows = form["tree"].get_children()
        self.assertEqual([form["tree"].set(row, "label") for row in rows], ["P", "B", "A"])
        form["ticked"].update({"0", "1"})  # a pair and a single: refused, nothing added
        with patch("metapool.gui.app.messagebox.showerror") as refused:
            form["add"]()
        refused.assert_called_once()
        self.assertEqual(app._all_samples(), [])
        form["ticked"].clear()
        form["ticked"].update({"1", "2"})
        form["add"]()
        self.assertEqual([Path(r1).name for r1, _ in app._all_samples()], ["B.clean.fq.gz", "A.clean.fq.gz"])
        self.assertEqual([app._sample_label(r1) for r1, _ in app._all_samples()], ["B", "A"])


if __name__ == "__main__":
    unittest.main()
