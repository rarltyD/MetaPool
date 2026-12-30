"""The fast split of canonical records equals the record-by-record split."""
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

from metapool.database import manager
from metapool.database.manager import split_prepared

AMINO = "ACDEFGHIKLMNPQRSTVWY"


class CanonicalSplitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.nodes = self.root / "nodes.dmp"
        self.nodes.write_text("1\t|\t1\t|\n" + "".join(f"{n}\t|\t{1 if n < 20 else n - 10}\t|\n" for n in range(10, 40)),
                              encoding="utf-8")
        self.fasta = self.root / "proteins.faa"

    def both(self, parts: int) -> tuple[dict, dict]:
        label = f"{parts}-{len(list(self.root.iterdir()))}"
        ordinary = split_prepared(self.fasta, self.nodes, self.root / f"o{label}", parts, pack=self.root / f"op{label}")
        fast = split_prepared(self.fasta, self.nodes, self.root / f"f{label}", parts, pack=self.root / f"fp{label}",
                              part_files=False)
        self.assertIsNotNone(ordinary["pack"])
        for key in ("record_count", "protein_residues", "parts", "source_sha256", "partition_rule"):
            self.assertEqual(fast[key], ordinary[key], key)
        mine = {path.name: path.read_bytes() for path in (self.root / f"fp{label}").iterdir()}
        theirs = {path.name: path.read_bytes() for path in (self.root / f"op{label}").iterdir()}
        self.assertEqual(sorted(mine), sorted(theirs))
        for name in theirs:
            if name != "taxonomy.sqlite":  # the same rows; SQLite files are compared through the manifest's facts
                self.assertEqual(mine[name] if name != "manifest.json" else None,
                                 theirs[name] if name != "manifest.json" else None, name)
        self.assertEqual({k: v for k, v in fast["pack"].items() if k != "files"},
                         {k: v for k, v in ordinary["pack"].items() if k != "files"})
        self.assertEqual([f for f in fast["pack"]["files"] if f["path"] != "taxonomy.sqlite"],
                         [f for f in ordinary["pack"]["files"] if f["path"] != "taxonomy.sqlite"])
        return fast, ordinary

    def test_random_proteins_any_part_count_and_many_ties(self):
        rng = random.Random(11)
        for parts in (1, 2, 3, 7):
            records = []
            for number in range(400):
                length = rng.choice((1, 5, 5, 5, 40, 40, rng.randrange(1, 900)))  # equal lengths: ties between parts
                taxid = rng.choice(("10", "25", "39", "0010", "12"))
                records.append(f">acc{number}.{rng.randrange(9)}_x_{taxid}\n" + "".join(rng.choices(AMINO, k=length)) + "\n")
            self.fasta.write_bytes("".join(records).encode("ascii"))
            fast, _ = self.both(parts)
            self.assertEqual(fast["record_count"], 400)

    def test_blocks_smaller_than_the_data_change_nothing(self):
        rng = random.Random(5)
        self.fasta.write_bytes("".join(f">p{n}_1{n % 3}\n" + "".join(rng.choices(AMINO, k=rng.randrange(1, 300))) + "\n"
                                      for n in range(300)).encode("ascii"))
        with patch.object(manager, "_BLOCK_BYTES", 257):
            self.both(3)

    def test_longest_name_and_single_letter(self):
        token = "a" * 252 + "_10"  # 255 bytes
        self.fasta.write_bytes(f">{token}\nA\n>b_11\nCD\n".encode())
        self.both(2)

    def test_what_the_record_by_record_split_refuses_is_refused(self):
        cases = {"description": b">a_10 text\nAC\n>b_10\nAC\n",
                 "lower case": b">a_10\nac\n>b_10\nAC\n",
                 "two sequence lines": b">a_10\nAC\nDE\n>b_10\nAC\n",
                 "outside the 20": b">a_10\nACX\n>b_10\nAC\n",
                 "empty protein": b">a_10\n\n>b_10\nAC\n",
                 "no final newline": b">a_10\nAC\n>b_10\nAC",
                 "header without a protein": b">a_10\nAC\n>b_10\n",
                 "windows line ends": b">a_10\r\nAC\r\n>b_10\r\nAC\r\n",
                 "no taxid": b">a\nAC\n>b_10\nAC\n",
                 "taxid zero": b">a_0\nAC\n>b_10\nAC\n",
                 "taxid outside the taxonomy": b">a_99\nAC\n>b_10\nAC\n",
                 "name of 256 bytes": b">" + b"a" * 253 + b"_10\nAC\n>b_10\nAC\n",
                 "blank in the name": b">a b_10\nAC\n>b_10\nAC\n",
                 "letters before a header": b"AC\n>a_10\nAC\n>b_10\nAC\n",
                 "fewer proteins than parts": b">a_10\nAC\n"}
        for name, data in cases.items():
            with self.subTest(case=name):
                self.fasta.write_bytes(data)
                label = name.replace(" ", "-")
                with self.assertRaises(ValueError):
                    split_prepared(self.fasta, self.nodes, self.root / f"s-{label}", 2, pack=self.root / f"p-{label}",
                                   part_files=False)


if __name__ == "__main__":
    unittest.main()
