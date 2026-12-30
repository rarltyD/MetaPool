import csv
import json
from pathlib import Path
import tempfile
import unittest
import sqlite3

from metapool.results.report import build_report, read_taxa_page, ReportError


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.metadata = self.root / "reads.jsonl"
        with self.metadata.open("w", encoding="utf-8") as stream:
            for ordinal in range(1, 5):
                stream.write(json.dumps({"id": f"mp{ordinal}", "ordinal": ordinal, "header1": "duplicate\tfirst", "header2": "duplicate/2"}) + "\n")
        self.output = self.root / "classification.tsv"
        self.output.write_text("C\tmp3\t10\t90\nU\tmp2\t0\nC\tmp1\t10\t85\nC\tmp4\t20\t70\n")
        self.names = self.root / "names.dmp"
        self.names.write_text("10\t|\tSpecies <A>\t|\t\t|\tscientific name\t|\n20\t|\tSpecies B\t|\t\t|\tscientific name\t|\n")

    def tearDown(self):
        self.temp.cleanup()

    def test_pairs_duplicate_headers_denominators_and_missing_metric(self):
        report = build_report(self.output, self.metadata, self.root / "report", profile_mode="greedy", paired=True, names=self.names, experimental=True)
        summary = json.loads((report / "summary.json").read_text())
        self.assertEqual((summary["objects"], summary["classified"], summary["unclassified"]), (4, 3, 1))
        self.assertEqual(summary["object_type"], "read_pair")
        with (report / "taxa.tsv").open(newline="") as stream:
            rows = list(csv.DictReader(stream, delimiter="\t"))
        self.assertEqual(rows[0]["objects"], "2")
        self.assertEqual(rows[0]["percent_all_objects"], "50.00000000")
        self.assertEqual(rows[0]["percent_classified_objects"], "66.66666667")
        with (report / "objects.csv").open(newline="") as stream:
            objects = list(csv.DictReader(stream))
        self.assertEqual([row["ordinal"] for row in objects], ["1", "2", "3", "4"])
        self.assertEqual(objects[1]["greedy_score"], "")
        self.assertEqual(objects[0]["input_header_r1"], "duplicate\tfirst")
        self.assertEqual(read_taxa_page(report, offset=1, limit=1), [{"taxid": 20, "name": "Species B", "objects": 1}])
        rendered = (report / "report.html").read_text(encoding="utf-8")
        self.assertIn("Species &lt;A&gt;", rendered)
        self.assertIn("Experimental partitioned", rendered)

    def test_missing_and_duplicate_objects_never_publish_report(self):
        for content in ("U\tmp1\t0\n", "U\tmp1\t0\nU\tmp1\t0\n", "U\tunknown\t0\n"):
            self.output.write_text(content)
            with self.assertRaises(ReportError):
                build_report(self.output, self.metadata, self.root / "report", profile_mode="mem", paired=True)
            self.assertFalse((self.root / "report").exists())

    def test_readonly_paging_escapes_filename_and_never_creates_missing_database(self):
        report = build_report(self.output, self.metadata, self.root / "отчёт # %",
                              profile_mode="mem", paired=True, names=self.names)
        database = report / "results.sqlite"
        before = database.read_bytes()
        self.assertEqual([row["taxid"] for row in read_taxa_page(report)], [10, 20])
        self.assertEqual(database.read_bytes(), before)
        missing = self.root / "missing # %"
        missing.mkdir()
        with self.assertRaises(sqlite3.OperationalError):
            read_taxa_page(missing)
        self.assertFalse((missing / "results.sqlite").exists())

    def test_mem_replay_report_distinguishes_the_scoped_checked_workflow(self):
        report = build_report(self.output, self.metadata, self.root / "report", profile_mode="mem",
                              paired=True, experimental=True, execution_mode="mem_replay")
        rendered = (report / "report.html").read_text(encoding="utf-8")
        self.assertIn("MEM over all parts", rendered)
        # what is verified now, not the «small control data» of 0.1.x
        self.assertIn("nr_euk 2023 in 47 parts", rendered)
        self.assertNotIn("small control data", rendered)
        self.assertNotIn("известны расхождения MEM", rendered)
        self.assertEqual(json.loads((report / "summary.json").read_text())["execution_mode"], "mem_replay")

    def test_a_cancellation_at_any_moment_never_publishes(self):
        nodes = self.root / "nodes.dmp"
        nodes.write_text("1\t|\t1\t|\tno rank\t|\n10\t|\t1\t|\tspecies\t|\n20\t|\t1\t|\tspecies\t|\n")
        for moment in range(1, 1000):
            calls = 0

            def cancel():
                nonlocal calls
                calls += 1
                if calls == moment:
                    raise RuntimeError("cancel requested")
            try:
                build_report(self.output, self.metadata, self.root / "report", profile_mode="mem", paired=True,
                             names=self.names, nodes=nodes, check_cancelled=cancel)
            except RuntimeError as error:
                self.assertEqual(str(error), "cancel requested")
                self.assertFalse((self.root / "report").exists())
            else:
                break
        self.assertGreater(moment, 20)  # each read and each table among them
        self.assertTrue((self.root / "report" / "summary.json").is_file())

    def test_both_files_of_the_reads_hold_every_row_whatever_the_blocks(self):
        # written in one pass, a block of rows at a time
        reads = 2500
        with self.metadata.open("w", encoding="utf-8") as stream:
            for ordinal in range(1, reads + 1):
                stream.write(json.dumps({"id": f"mp{ordinal}", "ordinal": ordinal, "header1": f'r{ordinal} a,b\t"c"',
                                         "header2": None}) + "\n")
        self.output.write_text("".join(f"C\tmp{n}\t10\t{n}\n" if n % 3 else f"U\tmp{n}\t0\n"
                                       for n in reversed(range(1, reads + 1))))
        report = build_report(self.output, self.metadata, self.root / "report", profile_mode="mem", paired=False,
                              names=self.names)
        expected = [["ordinal", "object_id", "input_header_r1", "input_header_r2", "status", "taxid", "match_length_aa"]]
        expected += [[str(n), f"mp{n}", f'r{n} a,b\t"c"', "", "C" if n % 3 else "U", "10" if n % 3 else "0",
                      str(n) if n % 3 else ""] for n in range(1, reads + 1)]
        for name, delimiter in (("objects.tsv", "\t"), ("objects.csv", ",")):
            with (report / name).open(encoding="utf-8", newline="") as stream:
                self.assertEqual(list(csv.reader(stream, delimiter=delimiter)), expected)

    def test_input_that_repeats_an_id_or_skips_an_ordinal_is_refused(self):
        lines = self.metadata.read_text(encoding="utf-8").splitlines(keepends=True)
        for changed, said in (([*lines[:3], lines[3].replace("mp4", "mp1")], "Duplicate input metadata"),
                              ([lines[0], *lines[2:]], "contiguous unique ordinals"),
                              ([*lines[:3], lines[3].replace('"duplicate/2"', "null")], "paired/single mode"),
                              ([], "Empty input")):
            with self.subTest(said=said):
                self.metadata.write_text("".join(changed), encoding="utf-8")
                with self.assertRaisesRegex(ReportError, said):
                    build_report(self.output, self.metadata, self.root / "report", profile_mode="mem", paired=True)
                self.assertFalse((self.root / "report").exists())

    def test_greedy_replay_report_keeps_score_semantics_and_refuses_mem_profile(self):
        with self.assertRaisesRegex(ReportError, "Greedy profile"):
            build_report(self.output, self.metadata, self.root / "wrong", profile_mode="mem",
                         paired=True, experimental=True, execution_mode="greedy_replay")
        self.assertFalse((self.root / "wrong").exists())
        report = build_report(self.output, self.metadata, self.root / "report", profile_mode="greedy",
                              paired=True, experimental=True, execution_mode="greedy_replay")
        summary = json.loads((report / "summary.json").read_text())
        self.assertEqual(summary["metric_type"], "greedy_score")
        self.assertEqual(summary["execution_mode"], "greedy_replay")
        rendered = (report / "report.html").read_text(encoding="utf-8")
        self.assertIn("all selected database parts", rendered)
        self.assertIn("on a large real database it has not been compared yet", rendered)
        self.assertNotIn("известны расхождения MEM", rendered)


if __name__ == "__main__":
    unittest.main()
