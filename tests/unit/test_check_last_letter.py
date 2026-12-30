"""scripts/check_last_letter.py — pieces of a part and Kaiju's answers."""
import importlib.util
from pathlib import Path
import random
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("check_last_letter", ROOT / "scripts" / "check_last_letter.py")
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


class Part:
    """The few _Part fields the check reads."""
    def __init__(self, records):
        self.seq = b"".join(records)
        self.off = [0]
        for record in records:
            self.off.append(self.off[-1] + len(record))
        self.records = len(records)


class CheckLastLetterTests(unittest.TestCase):
    def test_pieces_end_with_the_letter_and_are_inside_a_record(self):
        records = [b"MKAYLLY" * 5, b"ACDEFGHIK" * 4, b"MY"]
        view = Part(records)
        found = check.pieces(view, b"Y", 50, 10, random.Random(3))
        self.assertEqual(len(found), 50)
        for piece in found:
            self.assertEqual((len(piece), piece[-1:]), (10, b"Y"))
            self.assertTrue(any(piece in record for record in records))
        self.assertEqual(check.pieces(Part([b"MY"]), b"Y", 5, 10, random.Random(1)), [])  # too short

    def test_answers_read_lengths_and_unclassified(self):
        folder = Path(tempfile.mkdtemp())
        out = folder / "k.out"
        out.write_text("C\tY0\t562\t24\t1,\tWP_1,\tAAA,\nU\tA1\t0\nC\tY2\t562\t23\t1,\tx,\ty,\n")
        self.assertEqual(check.answers(out), {"Y0": 24, "A1": 0, "Y2": 23})


if __name__ == "__main__":
    unittest.main()
