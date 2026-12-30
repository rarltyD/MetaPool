import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from metapool.results import folder as results_folder
from metapool.results.folder import save_results_folder
from metapool.results.report import build_report


class ResultsFolderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="MetaPool папка # ")
        self.root = Path(self.temp.name)
        self.results = self.root / "runs/run-1/results"
        self.results.mkdir(parents=True)
        (self.results / "reads.jsonl").write_text(json.dumps({"id": "mp1", "ordinal": 1, "header1": "r1", "header2": None}) + "\n",
                                                 encoding="utf-8")
        (self.results / "classification.tsv").write_text("C\tmp1\t10\t40\n", encoding="utf-8")
        for name in ("summary.json", "completion.json"):
            (self.results / name).write_text("{}\n", encoding="utf-8")
        build_report(self.results / "classification.tsv", self.results / "reads.jsonl", self.results / "report",
                     profile_mode="mem", paired=False)
        self.out = self.root / "Мои результаты"
        self.out.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def add_kaiju(self):
        kaiju = self.results / "kaiju"
        kaiju.mkdir()
        for name in ("kaiju.out", "krona.html", "summary_genus.tsv", "README.txt"):
            (kaiju / name).write_text(name, encoding="utf-8")

    def test_a_certified_save_copies_only_the_certificate_and_checks_against_it(self):
        # `metapool export`: the completion certificate decides what is copied and
        # what each copy must be, not the files as they are now
        import hashlib
        certified = {path.relative_to(self.results).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                     for path in self.results.rglob("*") if path.is_file()}
        folder = save_results_folder(self.results, self.out, "run-1", certified=certified)
        self.assertTrue((folder / "report/report.html").is_file())
        extra = self.results / "report" / "extra.tsv"
        extra.write_text("x\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "does not list: report/extra.tsv"):
            save_results_folder(self.results, self.out, "run-2", certified=certified)
        extra.unlink()
        (self.results / "report" / "taxa.tsv").write_text("changed\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "The file report/taxa.tsv was changed after the analysis"):
            save_results_folder(self.results, self.out, "run-3", certified=certified)
        (self.results / "report" / "taxa.tsv").unlink()
        with self.assertRaisesRegex(ValueError, "lack the file report/taxa.tsv, which the completion certificate lists"):
            save_results_folder(self.results, self.out, "run-4", certified=certified)
        self.assertEqual(sorted(path.name for path in self.out.iterdir()), ["MetaPool_run-1"])  # nothing else left

    def test_the_window_saves_what_the_analysis_wrote_not_what_became_of_it(self):
        """The window gives no certificate: the one among the results is read. A table opened in another program
        and saved there by mistake was copied, compared with itself and announced as saved."""
        import hashlib
        files = {path.relative_to(self.results).as_posix(): {"sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                                                             "size_bytes": path.stat().st_size}
                 for path in self.results.rglob("*") if path.is_file() and path.name != "completion.json"}
        certificate = self.results / "completion.json"
        certificate.write_text(json.dumps({"schema_version": 1, "files": files}), encoding="utf-8")
        whole = save_results_folder(self.results, self.out, "run-1")
        table, before = self.results / "report" / "taxa.tsv", (self.results / "report" / "taxa.tsv").read_bytes()
        table.write_bytes(before.replace(b"10", b"11", 1))
        with self.assertRaisesRegex(ValueError, "The file report/taxa.tsv was changed after the analysis had ended"):
            save_results_folder(self.results, self.out, "run-2")
        table.write_bytes(before)
        # A file the certificate does not know is copied and compared with itself, as ever.
        (self.results / "report" / "my notes.txt").write_text("x", encoding="utf-8")
        self.assertTrue((save_results_folder(self.results, self.out, "run-3") / "report" / "my notes.txt").is_file())
        # A saved folder is a source too (a turn kept only there), its files under their names there.
        (whole / "raw" / "classification.tsv").write_text("C\tmp1\t11\t40\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "The file raw/classification.tsv was changed"):
            save_results_folder(whole, self.root, "run-4")
        certificate.write_text("not a certificate", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "completion.json was changed"):
            save_results_folder(self.results, self.out, "run-5")
        self.assertEqual(sorted(path.name for path in self.out.iterdir()), ["MetaPool_run-1", "MetaPool_run-3"])

    def test_layout_readme_and_krona_shortcut(self):
        self.add_kaiju()
        folder = save_results_folder(self.results, self.out, "run-1")
        self.assertEqual(folder.name, "MetaPool_run-1")
        self.assertEqual((folder / "krona.html").read_text(encoding="utf-8"), "krona.html")
        for relative in ("report/report.html", "report/results.sqlite", "report/taxa.tsv", "kaiju/kaiju.out",
                         "kaiju/summary_genus.tsv", "raw/classification.tsv", "raw/reads.jsonl", "raw/completion.json"):
            self.assertTrue((folder / relative).is_file(), relative)
        readme = (folder / "README.txt").read_text(encoding="utf-8")
        self.assertIn("run-1", readme)
        self.assertNotIn("no kaiju/ folder", readme)
        self.assertEqual([path.name for path in self.out.iterdir()], ["MetaPool_run-1"])

    def test_second_save_never_replaces_and_v9_result_is_explained(self):
        first = save_results_folder(self.results, self.out, "run-1")
        (first / "my notes.txt").write_text("keep", encoding="utf-8")
        second = save_results_folder(self.results, self.out, "run-1")
        self.assertEqual(second.name, "MetaPool_run-1_2")
        self.assertEqual((first / "my notes.txt").read_text(encoding="utf-8"), "keep")
        self.assertFalse((second / "krona.html").exists())
        self.assertIn("no kaiju/ folder", (second / "README.txt").read_text(encoding="utf-8"))
        self.assertFalse([path for path in self.out.iterdir() if path.name.startswith(".")])

    def test_another_program_took_the_name_in_this_very_instant(self):
        """The name was free when it was looked for: a folder made meanwhile, full or empty, is not touched, and the copy gets the next name."""
        rename = results_folder.rename_new
        for run_id, files in (("full", ["theirs"]), ("empty", [])):
            def taken_first(source, target):
                if not (self.out / f"MetaPool_{run_id}").exists():
                    Path(target).mkdir()
                    for name in files:
                        (Path(target) / name).touch()
                rename(source, target)
            with self.subTest(run_id), patch.object(results_folder, "rename_new", taken_first):
                saved = save_results_folder(self.results, self.out, run_id)
                self.assertEqual(saved.name, f"MetaPool_{run_id}_2")
                self.assertEqual([path.name for path in (self.out / f"MetaPool_{run_id}").iterdir()], files)
        self.assertFalse([path for path in self.out.iterdir() if path.name.startswith(".")])

    def test_rejects_destination_inside_results_and_non_results(self):
        with self.assertRaisesRegex(ValueError, "outside the analysis results"):
            save_results_folder(self.results, self.results / "report", "run-1")
        with self.assertRaisesRegex(ValueError, "completed MetaPool analysis"):
            save_results_folder(self.out, self.root, "run-1")

    def test_cancellation_leaves_no_partial_folder(self):
        calls = 0

        def cancel():
            nonlocal calls
            calls += 1
            if calls == 3:
                raise RuntimeError("cancel")
        with self.assertRaisesRegex(RuntimeError, "cancel"):
            save_results_folder(self.results, self.out, "run-1", check_cancelled=cancel)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_a_large_file_is_checked_while_it_is_copied(self):
        # Stop and the room check of an analysis in turns work inside one large file
        size = 17 * 1024 * 1024
        (self.results / "resources.json").write_bytes(bytes(range(256)) * (size // 256))
        inside = []

        def check():
            partial = list(self.out.glob(".MetaPool_run-1.partial-*/raw/resources.json"))
            if partial and 0 < partial[0].stat().st_size < size:
                inside.append(partial[0].stat().st_size)
                raise RuntimeError("inside the file")
        with self.assertRaisesRegex(RuntimeError, "inside the file"):
            save_results_folder(self.results, self.out, "run-1", check_cancelled=check)
        self.assertEqual(len(inside), 1)
        self.assertEqual(list(self.out.iterdir()), [])          # the partial copy is removed whole
        saved = save_results_folder(self.results, self.out, "run-1")
        self.assertEqual((Path(saved) / "raw/resources.json").read_bytes(), (self.results / "resources.json").read_bytes())

    def test_the_folder_name_is_one_plain_name(self):
        # `metapool run --name` goes into MetaPool_<name>
        from metapool.results.folder import check_folder_name
        for good in ("1_S1", "Почва 2026", "run-20261119-a1b2"):
            self.assertEqual(check_folder_name(good), good)
        for bad in ("", " ", "a/b", "a\\b", "C:x", "x?", ".hidden", "trail.", "tab\tname", "x" * 121):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                check_folder_name(bad)


if __name__ == "__main__":
    unittest.main()
