"""Samples from a folder: R1/R2 pairs found by their common name («From folder»)."""
from pathlib import Path
import tempfile
import unittest

from metapool.gui.samples import numbered, pair_by_common_name, read_files, split_suffix, unique_labels


class FolderSampleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)

    def files(self, *names):
        for name in names:
            (self.folder / name).write_text("@r\nACGT\n+\nIIII\n", encoding="utf-8")
        return read_files(self.folder)

    def test_usual_mate_names_are_paired_under_their_common_name(self):
        paths = self.files("A_S1_L001_R1_001.fastq.gz", "A_S1_L001_R2_001.fastq.gz",
                           "bee_1.fq", "bee_2.fq", "fish.R1.fq.gz", "fish.R2.fq.gz", "notes.txt")
        pairs, singles, labels = pair_by_common_name(paths)
        self.assertEqual([(a.name, b.name) for a, b in pairs],
                         [("A_S1_L001_R1_001.fastq.gz", "A_S1_L001_R2_001.fastq.gz"),
                          ("bee_1.fq", "bee_2.fq"), ("fish.R1.fq.gz", "fish.R2.fq.gz")])
        self.assertEqual(labels, ["A_S1_L001", "bee", "fish"])
        self.assertEqual(singles, [])

    def test_the_pairs_that_metacleaner_wrote_are_pairs(self):
        """A folder of cleaned samples gave two samples of single reads for every pair."""
        names = ["A_R1.clean.fq.gz", "A_R2.clean.fq.gz", "A_R1.host.fq.gz", "A_R2.host.fq.gz", "water.clean.fq.gz"]
        pairs, singles, labels = pair_by_common_name([Path(name) for name in names])
        self.assertEqual([(a.name, b.name) for a, b in pairs], [tuple(names[:2]), tuple(names[2:4])])
        self.assertEqual(labels, ["A", "A.host"])
        self.assertEqual([path.name for path, _ in singles], [names[4]])

    def test_no_file_is_lost_for_its_name(self):
        """A line break at the end of a name, which Linux allows, passed for the end of the name."""
        names = ["A_R1.fq", "A_R1\n.fq", "A_R2.fq"]
        pairs, singles, _ = pair_by_common_name([Path(name) for name in names])
        self.assertEqual([(a.name, b.name) for a, b in pairs], [("A_R1.fq", "A_R2.fq")])
        self.assertEqual([path.name for path, _ in singles], ["A_R1\n.fq"])

    def test_a_lone_mate_or_other_name_is_single_end(self):
        paths = self.files("lone_R1.fq", "water.fasta", "mixed_R1.fq", "mixed_R2.fq.gz", "sample10_1.fq")
        pairs, singles, _ = pair_by_common_name(paths)
        self.assertEqual(pairs, [])
        self.assertEqual([(path.name, label) for path, label in singles],
                         [("lone_R1.fq", "lone_R1"), ("mixed_R1.fq", "mixed_R1"), ("mixed_R2.fq.gz", "mixed_R2"),
                          ("sample10_1.fq", "sample10_1"), ("water.fasta", "water")])

    def test_names_that_differ_only_in_case_are_different_files(self):
        """On Linux: S_r1.fq took the place of S_R1.fq, without a word."""
        names = ["S_r1.fq", "S_R1.fq", "S_R2.fq", "S_r2.fq", "T_R1.fq", "T_r2.fq", "U_R1.fq", "U_R1.FQ", "U_R2.fq"]
        pairs, singles, labels = pair_by_common_name([Path(name) for name in names])
        self.assertEqual(sorted((a.name, b.name) for a, b in pairs),
                         [("S_R1.fq", "S_R2.fq"), ("S_r1.fq", "S_r2.fq"), ("T_R1.fq", "T_r2.fq"), ("U_R1.fq", "U_R2.fq")])
        self.assertEqual((sorted(labels), [path.name for path, _ in singles]), (["S", "S", "T", "U"], ["U_R1.FQ"]))

    def test_suffixes_and_labels(self):
        self.assertEqual(split_suffix("x.FQ.GZ"), ("x", ".FQ.GZ"))
        self.assertIsNone(split_suffix("x.txt"))
        self.assertIsNone(split_suffix(".fq"))
        self.assertEqual(unique_labels(["reads_1.fq.gz", "reads_1.fq.gz", "b", " a\tb "]),
                         ["reads_1.fq.gz", "reads_1.fq.gz (2)", "b", "a b"])

    def test_a_number_never_makes_a_name_that_is_there(self):
        """«S», «S (2)» and «S» became «S», «S (2)» and «S (2)»: two samples of one name."""
        self.assertEqual(unique_labels(["S", "S (2)", "S", "S"]), ["S", "S (2)", "S (3)", "S (4)"])
        self.assertEqual(unique_labels(["S", "S", "S (2)", "S (2)"]), ["S", "S (3)", "S (2)", "S (2) (2)"])
        self.assertEqual(unique_labels(["", " ", "sample"]), ["sample", "sample (2)", "sample (3)"])
        self.assertEqual(numbered(["Bee", "bee", "BEE (2)", "water"], str.casefold), ["Bee", "bee (3)", "BEE (2)", "water"])


if __name__ == "__main__":
    unittest.main()
