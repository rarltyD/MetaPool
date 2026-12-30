"""A finished result against another kaiju.out (per read and per rank table)."""
import gzip
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from metapool.gui import i18n
from metapool.gui.app import MetaPoolApp
from metapool.results import compare_kaiju
from metapool.results.compare_kaiju import (CompareError, compare_reads, compare_tables, compare_with_other,
                                            comparison_folder, read_kaiju_out, read_summary)

OURS = "C\tr1\t613\t15\nC\tr2\t2\t13\nU\tr3\t0\n"
HEADER = "file\tpercent\treads\ttaxon_id\ttaxon_name\n"


def write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


class ReadTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())

    def test_three_and_four_column_files(self):
        rows, metric = read_kaiju_out(write(self.folder / "a.out", OURS))
        self.assertEqual((rows["r1"], rows["r3"], metric), ([("C", 613, 15)], [("U", 0, None)], True))
        rows, metric = read_kaiju_out(write(self.folder / "b.out", "C\tr1\t613\nU\tr3\t0\n"))
        self.assertEqual((rows["r1"], metric), ([("C", 613, None)], False))

    def test_gzip_is_read(self):
        with gzip.open(self.folder / "c.out.gz", "wt", encoding="utf-8") as stream:
            stream.write(OURS)
        self.assertEqual(len(read_kaiju_out(self.folder / "c.out.gz")[0]), 3)

    def test_a_damaged_archive_is_refused_in_words(self):
        # only the comparison's own errors were shown as a refusal; these ended it with a program error
        whole = gzip.compress(b"U\tread1\t0\n" * 5000)
        folder = Path(tempfile.mkdtemp())
        for name, data in (("cut.out.gz", whole[:-20]), ("plain.out.gz", b"U\tread1\t0\n"),
                           ("bits.out.gz", whole[:20] + bytes([whole[20] ^ 255]) + whole[21:]),
                           ("latin.out", b"U\tr\xe9ad\t0\n")):
            (folder / name).write_bytes(data)
            with self.subTest(file=name), self.assertRaises(CompareError):
                compare_with_other(ours_kaiju=folder, other=folder / name, work=folder / "work", nodes=folder,
                                   names=folder, kaiju2table=folder, ranks=(), run_tool=lambda argv: None)

    def test_bad_lines_stop_with_their_number(self):
        for text, message in (("C\tr1\n", "line 1"), ("C\tr1\t613\nX\tr2\t1\n", "line 2"),
                              ("C\tr1\tabc\n", "not a number"),
                              ("U\tr1\t5\n", "unclassified"),
                              # a file cut inside its last record: that length would be compared as a match
                              # of another length, and the files called equal
                              ("C\tr1\t613\t15\nC\tr2\t613\t12", "was cut")):
            with self.assertRaisesRegex(CompareError, message):
                read_kaiju_out(write(self.folder / "bad.out", text))


class CompareTests(unittest.TestCase):
    def test_identical_reads_in_another_order_and_without_lengths(self):
        ours = {"r1": [("C", 613, 15)], "r2": [("C", 2, 13)], "r3": [("U", 0, None)]}
        theirs = {"r3": [("U", 0, None)], "r2": [("C", 2, None)], "r1": [("C", 613, None)]}
        report = compare_reads(ours, theirs, metric=False)
        self.assertTrue(report["equal"])
        self.assertEqual((report["classified_metapool"], report["classified_other"]), (2, 2))

    def test_every_kind_of_difference_is_counted(self):
        ours = {"r1": [("C", 613, 15)], "r2": [("C", 2, 13)], "r3": [("U", 0, None)], "r4": [("C", 5, 20)]}
        theirs = {"r1": [("C", 614, 15)], "r2": [("U", 0, None)], "r3": [("U", 0, None)], "r4": [("C", 5, 21)],
                  "r5": [("U", 0, None)]}
        report = compare_reads(ours, theirs, metric=True)
        self.assertEqual((report["taxid_differences"], report["status_differences"], report["length_differences"],
                          report["only_in_other"], report["only_in_metapool"], report["equal"]), (1, 1, 1, 1, 0, False))
        self.assertEqual({example["kind"] for example in report["examples"]}, {"taxid", "status", "length"})

    def test_reads_sharing_a_name_are_compared_as_a_group(self):
        folder = Path(tempfile.mkdtemp())
        ours, _ = read_kaiju_out(write(folder / "a.out", "C\tdup\t5\t20\nU\tdup\t0\nC\tr1\t613\t15\n"))
        same, _ = read_kaiju_out(write(folder / "b.out", "U\tdup\t0\nC\tr1\t613\nC\tdup\t5\n"))
        self.assertEqual(len(ours["dup"]), 2)
        report = compare_reads(ours, same, metric=False)
        self.assertEqual((report["equal"], report["reads_metapool"], report["shared_names"]), (True, 3, 1))
        fewer, _ = read_kaiju_out(write(folder / "c.out", "U\tdup\t0\nC\tr1\t613\n"))
        report = compare_reads(ours, fewer, metric=False)
        self.assertEqual((report["equal"], report["only_in_metapool"]), (False, 1))

    def test_a_read_missing_from_its_group_does_not_shift_the_others(self):
        """Two reads named r, one of them classified, against a file that lacks the classified one: one read is
        missing, and the other is the same in both. It was counted as a difference of status as well."""
        ours = {"r": [("C", 42, 20), ("U", 0, None)]}
        report = compare_reads(ours, {"r": [("U", 0, None)]}, metric=True)
        self.assertEqual((report["only_in_metapool"], report["only_in_other"], report["status_differences"],
                          report["taxid_differences"], report["length_differences"], report["examples"]),
                         (1, 0, 0, 0, 0, []))
        self.assertFalse(report["equal"])
        back = compare_reads({"r": [("U", 0, None)]}, ours, metric=True)
        self.assertEqual((back["only_in_metapool"], back["only_in_other"], back["status_differences"]), (0, 1, 0))
        # What is left of a group is still compared: one of three reads has another length.
        theirs = {"r": [("U", 0, None), ("C", 42, 21), ("C", 7, 15)]}
        report = compare_reads({"r": [("C", 7, 15), ("C", 42, 20), ("U", 0, None)]}, theirs, metric=True)
        self.assertEqual((report["length_differences"], report["status_differences"], report["taxid_differences"],
                          report["examples"]),
                         (1, 0, 0, [{"read": "r", "kind": "length", "metapool": ["C", 42, 20], "other": ["C", 42, 21]}]))

    def test_tables_compare_rows_not_file_names(self):
        folder = Path(tempfile.mkdtemp())
        a = read_summary(write(folder / "a.tsv", HEADER + "/x/kaiju.out\t50.0\t2\t613\tSerratia\n"
                                                 "/x/kaiju.out\t50.0\t2\tNA\tunclassified\n"))
        b = read_summary(write(folder / "b.tsv", HEADER + "other.out\t50.000\t2\t613\tSerratia\n"
                                                 "other.out\t50.000\t2\tNA\tunclassified\n"))
        self.assertTrue(compare_tables(a, b)["equal"])
        c = read_summary(write(folder / "c.tsv", HEADER + "other.out\t75.0\t3\t613\tSerratia\n"
                                                 "other.out\t25.0\t1\tNA\tunclassified\n"))
        report = compare_tables(a, c)
        self.assertEqual((report["equal"], report["different_rows"]), (False, 2))

    def test_whole_comparison_with_a_stand_in_for_kaiju2table(self):
        folder = Path(tempfile.mkdtemp())
        ours = folder / "kaiju"
        ours.mkdir()
        write(ours / "kaiju.out", OURS)
        table = HEADER + "f\t66.7\t2\t613\tSerratia\nf\t33.3\t1\tNA\tunclassified\n"
        for rank in ("genus", "species"):
            write(ours / f"summary_{rank}.tsv", table)
        other = write(folder / "mono.out", "U\tr3\t0\nC\tr2\t2\nC\tr1\t613\n")
        calls = []

        def kaiju2table(argv):
            calls.append(argv)
            write(Path(argv[argv.index("-o") + 1]), table)

        report = compare_with_other(ours_kaiju=ours, other=other, work=folder / "work", nodes=folder / "nodes.dmp",
                                    names=folder / "names.dmp", kaiju2table=Path("kaiju2table"),
                                    ranks=("genus", "species"), run_tool=kaiju2table)
        self.assertTrue(report["equal"])
        self.assertEqual(len(calls), 2)
        self.assertIn(str(folder / "nodes.dmp"), calls[0])  # the result's own taxonomy
        self.assertFalse(report["reads"]["length_compared"])


class FolderTests(unittest.TestCase):
    """Two windows may compare one result with the same file at once."""
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.run_folder = Path(temporary.name) / "run"
        self.folder = self.run_folder / "comparisons" / "same"

    def fill(self, work: Path, text: str) -> None:
        write(work / "other.kaiju.out", OURS)
        write(work / "comparison.json", text)

    def left(self) -> list[str]:
        return sorted(path.relative_to(self.folder.parent).as_posix() for path in self.folder.parent.rglob("*"))

    def test_each_has_a_folder_of_its_own_and_the_last_one_stays(self):
        with comparison_folder(self.run_folder, "same") as first:
            self.fill(first, "first")
            with comparison_folder(self.run_folder, "same") as second:
                self.assertNotEqual(first, second)
                self.fill(second, "second")
            self.assertEqual((self.folder / "comparison.json").read_text(), "second")
            self.assertEqual((first / "other.kaiju.out").read_text(), OURS)     # nobody touched it meanwhile
        self.assertEqual((self.folder / "comparison.json").read_text(), "first")
        self.assertEqual(self.left(), ["same", "same/comparison.json"])     # the copy of the other output is not kept

    def test_two_that_end_in_one_instant(self):
        rename = compare_kaiju.rename_new

        def taken_first(source, target):
            target.mkdir()
            write(target / "comparison.json", "the other's")
            rename(source, target)
        with patch.object(compare_kaiju, "rename_new", taken_first), comparison_folder(self.run_folder, "same") as work:
            self.fill(work, "mine")
        self.assertEqual((self.folder / "comparison.json").read_text(), "the other's")
        self.assertEqual(self.left(), ["same", "same/comparison.json"])

    def test_a_failed_one_leaves_nothing_and_the_last_good_one_stays(self):
        with comparison_folder(self.run_folder, "same") as work:
            self.fill(work, "good")
        with self.assertRaises(FileExistsError), comparison_folder(self.run_folder, "same") as work:
            work.mkdir()        # what fails in the work itself is said, whatever its kind
        with self.assertRaises(CompareError), comparison_folder(self.run_folder, "same") as work:
            self.fill(work, "half")
            raise CompareError("line 3")
        self.assertEqual(self.left(), ["same", "same/comparison.json"])
        self.assertEqual((self.folder / "comparison.json").read_text(), "good")


class TextTests(unittest.TestCase):
    def test_the_english_report_has_no_russian(self):
        i18n.set_language("en")
        try:
            report = {"equal": False, "run_id": "20261105-095140-42dbc75f26f1",
                      "reads": {"reads_metapool": 3, "reads_other": 3, "classified_metapool": 2, "classified_other": 2,
                                "only_in_metapool": 0, "only_in_other": 0, "status_differences": 0,
                                "taxid_differences": 1, "length_compared": False, "length_differences": 0,
                                "examples": [{"read": "r1", "kind": "taxid", "metapool": ["C", 613, 15],
                                              "other": ["C", 614, None]}]},
                      "ranks": {"genus": {"equal": True, "rows_metapool": 2, "different_rows": 0, "examples": []},
                                "species": {"equal": False, "rows_metapool": 2, "different_rows": 1,
                                            "examples": [{"taxon_id": "613", "taxon_name": "Serratia",
                                                          "metapool": 2, "other": 3}]}}}
            text = MetaPoolApp.comparison_text(report, {"run_id": report["run_id"], "sample": 1, "other": "mono.out"})
        finally:
            i18n.set_language("en")
        self.assertIsNone(re.search("[А-Яа-яЁё]", text))
        self.assertIn("RESULT: differences found", text)
        self.assertIn("taxid differences: 1", text)


if __name__ == "__main__":
    unittest.main()
