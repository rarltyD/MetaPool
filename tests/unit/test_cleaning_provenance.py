"""MetaPool and MetaCleaner's cleaning.json: shares before cleaning are claimed
only for files that are exactly the ones MetaCleaner wrote."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from metapool.cleaner.provenance import before_cleaning, cleaning_folders, find_cleaning, samples_cleaning


def write_cleaning(folder: Path, files: dict[str, bytes], *, paired: bool, records=100, removed=60) -> None:
    for name, data in files.items():
        (folder / name).write_bytes(data)
    sample = {"label": "S1", "paired": paired, "records": records, "removed": removed, "kept": records - removed,
              "outputs": [{"file": name, "sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}
                          for name, data in files.items()]}
    (folder / "cleaning.json").write_text(json.dumps({
        "program": "MetaCleaner", "version": "1.0",
        "host": {"id": "apis_mellifera_HAv3.1", "organism": "Apis mellifera", "accession": "GCF_003254395.2",
                 "kept": "chromosomes and mitochondrion"},
        "samples": [sample]}), encoding="utf-8")


class ProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.folder = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def test_matching_pair_is_found(self):
        write_cleaning(self.folder, {"S1_R1.clean.fq.gz": b"one", "S1_R2.clean.fq.gz": b"two"}, paired=True)
        found = find_cleaning(self.folder / "S1_R1.clean.fq.gz", self.folder / "S1_R2.clean.fq.gz")
        self.assertEqual((found["records_before"], found["removed"], found["kept"]), (100, 60, 40))
        self.assertEqual(found["host"]["accession"], "GCF_003254395.2")
        self.assertEqual(len(found["cleaning_json_sha256"]), 64)

    def test_a_changed_file_or_another_kind_claims_nothing(self):
        write_cleaning(self.folder, {"S1.clean.fq.gz": b"reads"}, paired=False)
        self.assertIsNotNone(find_cleaning(self.folder / "S1.clean.fq.gz"))
        self.assertIsNone(find_cleaning(self.folder / "S1.clean.fq.gz", self.folder / "S1.clean.fq.gz"))  # not a pair
        (self.folder / "S1.clean.fq.gz").write_bytes(b"other")  # same size, other bytes
        self.assertIsNone(find_cleaning(self.folder / "S1.clean.fq.gz"))
        (self.folder / "S1.clean.fq.gz").write_bytes(b"longer reads")
        self.assertIsNone(find_cleaning(self.folder / "S1.clean.fq.gz"))
        (self.folder / "plain.fq").write_bytes(b"x")
        self.assertIsNone(find_cleaning(self.folder / "plain.fq"))  # not listed

    def test_the_reads_taken_away_claim_nothing(self):
        """With --keep-host both files are in the record: the removed reads are no cleaned reads, and this
        sample's counts would be given for them."""
        write_cleaning(self.folder, {"S1.clean.fq.gz": b"kept", "S1.host.fq.gz": b"the host's"}, paired=False)
        self.assertIsNotNone(find_cleaning(self.folder / "S1.clean.fq.gz"))
        self.assertIsNone(find_cleaning(self.folder / "S1.host.fq.gz"))
        write_cleaning(self.folder, {"P_R1.clean.fq.gz": b"one", "P_R2.clean.fq.gz": b"two",
                                     "P_R1.host.fq.gz": b"three", "P_R2.host.fq.gz": b"four"}, paired=True)
        self.assertIsNotNone(find_cleaning(self.folder / "P_R1.clean.fq.gz", self.folder / "P_R2.clean.fq.gz"))
        self.assertIsNone(find_cleaning(self.folder / "P_R1.clean.fq.gz", self.folder / "P_R2.host.fq.gz"))
        self.assertIsNone(find_cleaning(self.folder / "P_R1.host.fq.gz", self.folder / "P_R2.host.fq.gz"))

    def test_reads_that_are_cleaned_once_more(self):
        """The sample is «water.clean» then, and the host's file has these letters in its name too."""
        folder = self.folder / "water.clean_2026"
        folder.mkdir()
        write_cleaning(folder, {"water.clean.clean.fa.gz": b"kept", "water.clean.host.fa.gz": b"the host's"}, paired=False)
        self.assertIsNotNone(find_cleaning(folder / "water.clean.clean.fa.gz"))
        self.assertIsNone(find_cleaning(folder / "water.clean.host.fa.gz"))
        self.assertEqual([found["files"] for found in cleaning_folders(self.folder)], [[str(folder / "water.clean.clean.fa.gz")]])

    def test_no_cleaning_json_or_another_program(self):
        (self.folder / "a.fq").write_bytes(b"x")
        self.assertIsNone(find_cleaning(self.folder / "a.fq"))
        (self.folder / "cleaning.json").write_text(json.dumps({"program": "Other", "samples": []}), encoding="utf-8")
        self.assertIsNone(find_cleaning(self.folder / "a.fq"))
        (self.folder / "cleaning.json").write_text("{broken", encoding="utf-8")
        self.assertIsNone(find_cleaning(self.folder / "a.fq"))

    def test_a_damaged_or_foreign_layout_claims_nothing_and_never_raises(self):
        """A cleaning.json of MetaCleaner's name but another layout (hand-edited, older, cut) is
        no KeyError or TypeError, which would stop the analysis from starting."""
        write_cleaning(self.folder, {"S1.clean.fq.gz": b"reads"}, paired=False)
        good = json.loads((self.folder / "cleaning.json").read_text(encoding="utf-8"))
        sample = good["samples"][0]
        layouts = [
            dict(good, samples={"S1": sample}),  # not a list
            dict(good, samples=["S1"]),  # a sample that is not an object
            dict(good, samples=[{key: value for key, value in sample.items() if key != "records"}]),  # no count
            dict(good, samples=[dict(sample, removed="many")]),  # not a number
            dict(good, samples=[dict(sample, removed=70)]),  # 70 + 40 != 100
            dict(good, samples=[dict(sample, outputs="S1.clean.fq.gz")]),  # outputs not a list of objects
            dict(good, host="bee"),  # host not an object: still found, host facts empty
        ]
        for number, layout in enumerate(layouts):
            (self.folder / "cleaning.json").write_text(json.dumps(layout), encoding="utf-8")
            found = find_cleaning(self.folder / "S1.clean.fq.gz")
            if number == len(layouts) - 1:
                self.assertEqual(found["host"], {"id": None, "organism": None, "accession": None, "kept": None})
            else:
                self.assertIsNone(found, layout)
        (self.folder / "cleaning.json").write_text(json.dumps([good]), encoding="utf-8")  # not an object
        self.assertIsNone(find_cleaning(self.folder / "S1.clean.fq.gz"))
        self.assertIsNone(samples_cleaning([{"number": 1, "label": "S1",
                                              "r1": str(self.folder / "S1.clean.fq.gz"), "r2": None}]))

    def test_totals_only_when_every_sample_was_cleaned(self):
        write_cleaning(self.folder, {"S1.clean.fq.gz": b"reads"}, paired=False)
        (self.folder / "S2.fq").write_bytes(b"x")
        samples = [{"number": 1, "label": "S1", "r1": str(self.folder / "S1.clean.fq.gz"), "r2": None},
                   {"number": 2, "label": "S2", "r1": str(self.folder / "S2.fq"), "r2": None}]
        cleaning = samples_cleaning(samples)
        self.assertEqual(before_cleaning(cleaning, 1), 100)
        self.assertIsNone(before_cleaning(cleaning, 2))
        self.assertIsNone(before_cleaning(cleaning, None))  # a mixed total would mean nothing
        self.assertEqual(before_cleaning(cleaning[:1], None), 100)
        self.assertIsNone(samples_cleaning(samples[1:]))

    def test_run_log_lines(self):
        from metapool.gui import i18n
        from metapool.gui.app import cleaning_lines
        write_cleaning(self.folder, {"S1.clean.fq.gz": b"reads"}, paired=False)
        samples = [{"number": 1, "label": "S1", "r1": str(self.folder / "S1.clean.fq.gz"), "r2": None}]
        try:
            i18n.set_language("ru")
            lines = cleaning_lines(samples_cleaning(samples), samples, 40, 30)
        finally:
            i18n.set_language("ru")
        text = "\n".join(lines)
        self.assertIn("до очистки 100, удалено как хозяин 60 (60,00\u00a0%), после очистки 40", text)
        self.assertIn("Apis mellifera (GCF_003254395.2)", text)
        self.assertIn("все прочтения до очистки — 100; после очистки (вход MetaPool) — 40; классифицированные — 30", text)
        self.assertEqual(cleaning_lines(None, samples, 40, 30), [])


if __name__ == "__main__":
    unittest.main()
