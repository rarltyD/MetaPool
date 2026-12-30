"""The identifier scripts/blastdb_volume.py prints for a BLAST defline."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import blastdb_volume as volume  # noqa: E402


class CutVolumeTests(unittest.TestCase):
    """A `.psq` that is cut short, or whose records do not end where the index says."""

    def volume(self, letters: bytes, bounds: tuple) -> "volume.Volume":
        whole = volume.Volume.__new__(volume.Volume)       # the files of a volume, without opening one
        whole.files, whole.headers, whole.sequences = {"phr": b"", "psq": letters}, (0, 0), bounds
        whole.count = 1
        return whole

    def test_letters_that_are_not_in_the_file_are_refused(self):
        for letters, bounds in ((b"\x00" + b"ACDE", (1, 9)),        # the file ends before the record does
                                (b"\x00" + b"ACDE" + b"X", (1, 5)),  # no NUL where the next record starts
                                (b"\x00" + b"ACDE", (9, 1))):        # the index itself is upside down
            with self.assertRaisesRegex(volume.FormatError, "cut short or damaged"):
                self.volume(letters, bounds).record(0)


class BestIdTests(unittest.TestCase):
    def test_accession_with_version_comes_first(self):
        ids = [(11, {"gi": 5}), (10, {"raw": b"\x30\x05db tag"}), (4, {1: b"AAB12345", 3: 2})]
        self.assertEqual(volume.best_id(ids), b"AAB12345.2")
        self.assertEqual(volume.best_id([(9, {1: b"WP_000000001", 3: 1})]), b"WP_000000001.1")
        self.assertEqual(volume.best_id([(7, {1: b"P12345"})]), b"P12345")  # no version

    def test_pdb_chain(self):
        self.assertEqual(volume.best_id([(14, {0: b"1ABC", 3: b"A"})]), b"1ABC_A")
        self.assertEqual(volume.best_id([(14, {0: b"1ABC", 1: ord("B")})]), b"1ABC_B")

    def test_name_only_prf_and_pir(self):
        self.assertEqual(volume.best_id([(11, {"gi": 7}), (13, {0: b"1906335A"})]), b"prf||1906335A")
        self.assertEqual(volume.best_id([(6, {0: b"S12345"})]), b"pir||S12345")

    def test_an_identifier_that_is_no_accession_does_not_stop_the_dump(self):
        # general, patent, backbone: a stand-in that can never equal an accession.version
        for number, prefix in ((10, b"gnl|"), (8, b"pat|"), (1, b"bbs|"), (20, b"unk20|")):
            text = volume.best_id([(11, {"gi": 9}), (number, {"raw": b"\xa0\x03 db|tag\x01 12"})])
            self.assertTrue(text.startswith(prefix), text)
            self.assertNotIn(b" ", text)
            self.assertNotIn(b"\x01", text)
            self.assertEqual(text.count(b"|"), 1)
        self.assertEqual(volume.other_id(10, b"\x00\x01"), b"gnl|id")
        # an accession in the same defline still wins
        self.assertEqual(volume.best_id([(10, {"raw": b"x"}), (12, {1: b"BAA00001", 3: 1})]), b"BAA00001.1")

    def test_gi_only_and_nothing(self):
        self.assertEqual(volume.best_id([(11, {"gi": 42})]), b"gi|42")
        with self.assertRaises(volume.FormatError):
            volume.best_id([])


if __name__ == "__main__":
    unittest.main()
