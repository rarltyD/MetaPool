import gzip
from pathlib import Path
import tempfile
import unittest
import json

from metapool.runtime.input import canonicalize, canonicalize_samples, names_differ, read_records


class InputTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="MetaPool имя ")
        self.root = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def test_repeated_names_are_unique_and_paired_ordinals_align(self):
        first, second = self.root / "R 1.fa", self.root / "R 2.fa"
        first.write_text(">same/1\nACGTAC\n>same/1 comment\nACGTACGTA\n", encoding="utf-8")
        second.write_text(">same/2\nTGCATG\n>same/2 comment\nTGCATG\n", encoding="utf-8")
        count = canonicalize(first, reads2=second, destination=self.root / "one.fa",
                             destination2=self.root / "two.fa", metadata=self.root / "ids.jsonl")
        self.assertEqual(count, 2)
        rows = [json.loads(line) for line in (self.root / "ids.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["id"] for row in rows], ["mp000000000001", "mp000000000002"])
        self.assertEqual([row["query_length"] for row in rows], [4.0, 5.0])
        self.assertIn("ACGTACGTA", (self.root / "one.fa").read_text())

    def test_mates_whose_names_differ_are_refused_with_their_names(self):
        """The message named the pair's number only; SRA's «run.1.1» and «run.1.2» are not Illumina's mates."""
        first, second = self.root / "sra_1.fq", self.root / "sra_2.fq"
        first.write_text("@run.1.1 length=4\nACGT\n+\nIIII\n", encoding="utf-8")
        second.write_text("@run.1.2 length=4\nACGT\n+\nIIII\n", encoding="utf-8")
        with self.assertRaises(ValueError) as raised:
            canonicalize(first, destination=self.root / "o1.fa", metadata=self.root / "m.jsonl", reads2=second,
                         destination2=self.root / "o2.fa")
        self.assertIn("R1/R2 names differ at pair 1: 'run.1.1' and 'run.1.2'", str(raised.exception))
        self.assertIn("first space, tab or /", str(raised.exception))
        long = "x" * 100
        self.assertIn("'" + "x" * 57 + "...'", names_differ(long, "y", 5))
        self.assertNotIn("length=4", names_differ("a b", "c d", 1))        # only what the pair is told apart by

    def test_paired_count_mismatch_is_not_silently_ignored(self):
        first, second = self.root / "a", self.root / "b"
        first.write_text(">a/1\nACG\n", encoding="utf-8")
        second.write_text(">a/2\nACG\n>b/2\nACG\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "counts differ"):
            canonicalize(first, reads2=second, destination=self.root / "one",
                         destination2=self.root / "two", metadata=self.root / "ids")
        self.assertFalse((self.root / "one").exists())
        self.assertTrue(first.exists())

    def test_invalid_fastq_fails_before_classification(self):
        path = self.root / "reads.fq"
        path.write_text("@a\nACGT\n+\n!!!\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "length mismatch"):
            canonicalize(path, destination=self.root / "one", metadata=self.root / "ids")

    def test_fastq_blank_lines_between_records_are_skipped_like_kaiju(self):
        path = self.root / "reads.fq"
        path.write_text("\n@a\nACGT\n+\nIIII\n\n\r\n@b\nGGCC\n+\nIIII\n\n", encoding="utf-8")
        self.assertEqual([(r.header, r.sequence) for r in read_records(path)],
                         [("a", "ACGT"), ("b", "GGCC")])

    def test_fastq_blank_line_inside_record_is_still_rejected(self):
        path = self.root / "reads.fq"
        path.write_text("@a\n\nACGT\n+\nIIII\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            list(read_records(path))

    def test_gzip_is_detected_by_content_not_suffix(self):
        payload = b"@a\nACGT\n+\nIIII\n"
        for name in ("reads.fastq", "reads.FQ.GZ", "reads.fq.gz"):
            path = self.root / name
            path.write_bytes(gzip.compress(payload))
            self.assertEqual([r.sequence for r in read_records(path)], ["ACGT"], name)
        plain = self.root / "plain.fa.gz"
        plain.write_text(">a\nACGT\n", encoding="utf-8")
        self.assertEqual([r.sequence for r in read_records(plain)], ["ACGT"])

    def test_truncated_gzip_is_a_clear_input_error(self):
        path = self.root / "reads.fq.gz"
        path.write_bytes(gzip.compress(b"@a\nACGT\n+\nIIII\n" * 50)[:-12])
        with self.assertRaisesRegex(ValueError, "damaged or truncated gzip"):
            list(read_records(path))

    def test_non_utf8_input_names_file_and_record(self):
        path = self.root / "latin1.fq"
        path.write_bytes(b"@a\nACGT\n+\nIIII\n@r\xe9\nACGT\n+\nIIII\n")
        with self.assertRaisesRegex(ValueError, r"latin1\.fq is not UTF-8 text at line 5"):
            canonicalize(path, destination=self.root / "one", metadata=self.root / "ids")
        self.assertFalse((self.root / "one").exists())
        packed = self.root / "latin1.fq.gz"
        packed.write_bytes(gzip.compress(path.read_bytes()))
        with self.assertRaisesRegex(ValueError, r"latin1\.fq\.gz is not UTF-8 text at line 5"):
            list(read_records(packed))

    def test_batch_ordinals_continue_and_record_the_sample(self):
        one, two = self.root / "one.fa", self.root / "two.fq"
        one.write_text(">a\nACGT\n>b\nACGTT\n", encoding="utf-8")
        two.write_text("@c\nACG\n+\nIII\n", encoding="utf-8")
        counts = canonicalize_samples([(one, None), (two, None)], destination=self.root / "out.fa",
                                      metadata=self.root / "ids.jsonl")
        self.assertEqual(counts, [2, 1])
        rows = [json.loads(line) for line in (self.root / "ids.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([(r["id"], r["ordinal"], r["sample"], r["header1"]) for r in rows],
                         [("mp000000000001", 1, 1, "a"), ("mp000000000002", 2, 1, "b"), ("mp000000000003", 3, 2, "c")])
        # A single sample keeps the earlier metadata layout exactly.
        canonicalize(one, destination=self.root / "single.fa", metadata=self.root / "single.jsonl")
        self.assertNotIn("sample", (self.root / "single.jsonl").read_text(encoding="utf-8"))

    def test_batch_pair_errors_name_the_sample(self):
        one, two = self.root / "r1.fa", self.root / "r2.fa"
        one.write_text(">x/1\nACGT\n", encoding="utf-8")
        two.write_text(">y/2\nACGT\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "sample 2: R1/R2 names differ at pair 1"):
            canonicalize_samples([(one, one), (one, two)], destination=self.root / "a", metadata=self.root / "m",
                                 destination2=self.root / "b")
        self.assertFalse((self.root / "a").exists())
        with self.assertRaisesRegex(ValueError, "all paired-end"):
            canonicalize_samples([(one, None), (one, two)], destination=self.root / "a", metadata=self.root / "m")

    def test_output_alias_is_rejected_and_input_preserved(self):
        path = self.root / "reads.fna"
        path.write_text(">a\nACGT\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "distinct"):
            canonicalize(path, destination=self.root / "same", metadata=self.root / "same")
        with self.assertRaises(FileExistsError):
            canonicalize(path, destination=path, metadata=self.root / "ids")
        self.assertEqual(path.read_text(encoding="utf-8"), ">a\nACGT\n")


if __name__ == "__main__":
    unittest.main()
