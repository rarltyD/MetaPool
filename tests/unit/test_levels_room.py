"""A group of Greedy by levels larger than the disk is cut to its first chunks (runtime/levels_room.py)."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from metapool.runtime import levels_room
from metapool.runtime.levels_room import chunks_that_fit, cut_passes, to_come
from metapool.runtime.store import JobError

NAMES = ["A", "1B", "1T", "2B", "2T", "3B", "3T"]
# Bytes of each file per 1,000 objects, measured on the medium fixture's database: requests and folds
MEASURED = {
    "dense": ({"A": 351, "1B": 283, "1T": 380, "2B": 305, "2T": 337, "3B": 276, "3T": 301},
              {"A": 463, "1B": 123, "1T": 16, "2B": 131, "2T": 15, "3B": 117, "3T": 18}),
    "miseq": ({"A": 1013, "1B": 1603, "1T": 2374, "2B": 1879, "2T": 2306, "3B": 1840, "3T": 2238},
              {"A": 1279, "1B": 727, "1T": 101, "2B": 831, "2T": 103, "3B": 795, "3T": 132}),
    "bee2": ({"A": 734, "1B": 1235, "1T": 2636, "2B": 1618, "2T": 2647, "3B": 1629, "3T": 2600},
             {"A": 998, "1B": 559, "1T": 104, "2B": 714, "2T": 111, "3B": 702, "3T": 142}),
    "bee3": ({"A": 608, "1B": 994, "1T": 1494, "2B": 1166, "2T": 1456, "3B": 1135, "3T": 1411},
             {"A": 781, "1B": 451, "1T": 64, "2B": 516, "2T": 66, "3B": 490, "3T": 83}),
}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class ForecastTests(unittest.TestCase):
    def test_the_forecast_follows_the_groups_that_were_measured(self):
        for sample, (requests, folds) in MEASURED.items():
            for number, name in enumerate(NAMES[1:], 1):
                known = {stage: requests[stage] for stage in NAMES[:number + 1]}
                # the fullest moment: a pass's merge, the part's own fold and the one written beside the files so far
                real = max(sum(requests[s] for s in NAMES[number + 1:last + 1])
                           + sum(folds[s] for s in NAMES[number:last + 1]) + 2 * folds[NAMES[last]]
                           for last in range(number, len(NAMES)))
                share = to_come(NAMES, name, known, 1) / real
                with self.subTest(sample=sample, before=name, share=round(share, 2)):
                    # before 1T is planned its size is a guess; from then on the forecast is close, and rather
                    # too high (the dense fixture, before 1T: 1.202) than too low
                    self.assertTrue(0.75 <= share <= 1.35 if name == "1B" else 0.85 <= share <= 1.25, share)

    def test_the_last_pass_writes_its_fold_only_and_more_parts_at_once_need_more(self):
        sizes = {name: 1000 for name in NAMES}
        self.assertAlmostEqual(to_come(NAMES, "3T", sizes, 1), 3 * 1000 * levels_room.T_FOLD)
        self.assertAlmostEqual(to_come(NAMES, "3T", sizes, 4), 6 * 1000 * levels_room.T_FOLD)
        self.assertEqual(to_come(NAMES[:3], "1B", {"A": 5, "1B": 0}, 1), 0)  # no candidate at all
        # what comes after the last pass does not lie beside the parts' folds of a pass: the larger of the two
        fold = 1000 * levels_room.T_FOLD
        self.assertAlmostEqual(to_come(NAMES, "3T", sizes, 4, 2 * fold), 6 * fold)
        self.assertAlmostEqual(to_come(NAMES, "3T", sizes, 4, 9 * fold), 10 * fold)
        with self.assertRaises(ValueError):
            to_come(NAMES, "A", {"A": 1}, 1)

    def test_a_group_is_cut_only_when_the_rest_would_not_fit(self):
        even, reads = [10] * 10, [100] * 10
        self.assertEqual(chunks_that_fit(even, reads, 1000, 500, 1000, 1), 10)
        # 500 held and 1000 to come: 95 % of (600 + 500) / 1500 of the group
        self.assertEqual(chunks_that_fit(even, reads, 600, 500, 1000, 1), 6)
        # what goes on fits: its share of what is held now and of what is to come
        for room in (0, 1, 250, 600, 999):
            kept = chunks_that_fit(even, reads, room, 500, 1000, 1)
            self.assertLessEqual(kept * 150, max(150, room + 500), room)
        # by the size of the chunks, not their number: a chunk of long reads weighs more
        self.assertEqual(chunks_that_fit([700, 100, 100, 100], [1, 256, 256, 256], 600, 500, 1000, 1), 1)

    def test_a_group_is_never_cut_below_the_smallest_one_or_to_nothing(self):
        even, reads = [10] * 10, [100] * 10
        self.assertEqual(chunks_that_fit(even, reads, 0, 0, 1000, 350), 4)   # the chunk that reaches 350 reads
        self.assertEqual(chunks_that_fit(even, reads, -50, 10, 1000, 1), 1)  # below the floor already
        self.assertEqual(chunks_that_fit(even, reads, 0, 0, 1000, 5000), 10)  # a group this small is left whole
        self.assertEqual(chunks_that_fit([10], [100], 0, 0, 1000, 1), 1)


class CutTests(unittest.TestCase):
    CHUNKS = [f"{number:012d}" for number in (1, 257, 513, 769)]

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name) / "greedy-levels"

    def write(self, chunks, finished=("A", "1B", "1T")):
        """The folder of a group of `chunks`: three finished passes, and pass 2B planned. The rows and folds of a
        chunk depend on that chunk alone, as mpgreedy's do."""
        self.folder.mkdir()
        rows = {"A": 5, "1B": 40, "1T": 3}
        for name in finished:
            requests, fold = b"", b""
            for number, chunk in enumerate(self.CHUNKS):
                if chunk not in chunks:
                    continue
                count = 0 if (name, number) == ("1T", 1) else rows[name] * (number + 1)  # a chunk may ask nothing
                for row in range(count):
                    requests += f"{chunk}\t{name[-1]}\tWORD{number}{'K' * (row * 7 % 90)}\t{row}\n".encode()
                    fold += f"{number}{row % 3}\n".encode()
            (self.folder / f"{name}.requests").write_bytes(requests)
            (self.folder / f"{name}.fold").write_bytes(fold)
            (self.folder / f"{name}.done.json").write_text(json.dumps(
                {"requests": sha(requests), "outputs": {f"{name}.fold": sha(fold)}}))
        identity = {"protocol": "metapool-greedy-levels-resume-v1", "chunks": [[c, sha(c.encode())] for c in chunks]}
        (self.folder / "identity.json").write_text(json.dumps(identity))

    def leftovers(self):
        for name in ("2B.requests", "thresholds.tsv", "chunks.tsv", "P1.requests", "P1.requests.part0001",
                     "P1.done.json", "plan-2B-000000000001.requests", "2B.fold.partial"):
            (self.folder / name).write_text("written again\n")

    def contents(self):
        return {path.name: (json.loads(path.read_text()) if path.suffix == ".json" else path.read_bytes())
                for path in sorted(self.folder.iterdir())}

    def test_a_cut_group_has_the_files_of_the_group_of_those_chunks_alone(self):
        for kept in (1, 2, 3):
            for block in (1 << 20, 64):  # rows longer than a block, boundaries inside one and between two
                with self.subTest(kept=kept, block=block):
                    self.write(self.CHUNKS[:kept])
                    alone = self.contents()
                    for path in self.folder.iterdir():
                        path.unlink()
                    self.folder.rmdir()
                    self.write(self.CHUNKS)
                    self.leftovers()
                    with small_blocks(block):
                        cut_passes(self.folder, NAMES, kept, lambda: None)
                    self.assertEqual(self.contents(), alone)
                    for path in self.folder.iterdir():
                        path.unlink()
                    self.folder.rmdir()

    def test_the_folder_belongs_to_the_old_group_until_every_pass_is_cut(self):
        # a stop at any write of the cut: identity.json still names every chunk, so a resume that prepared the
        # smaller group (its plan was written first) searches it afresh
        steps = []
        real = levels_room.atomic_json

        for stop in range(4):
            self.write(self.CHUNKS)
            self.leftovers()
            before = json.loads((self.folder / "identity.json").read_text())
            written = []

            def atomic_json(path, value):
                if len(written) == stop:
                    raise KeyboardInterrupt
                written.append(Path(path).name)
                real(path, value)
            with patch.object(levels_room, "atomic_json", atomic_json), self.assertRaises(KeyboardInterrupt):
                cut_passes(self.folder, NAMES, 2, lambda: None)
            self.assertEqual(json.loads((self.folder / "identity.json").read_text()), before)
            # and a pass whose files are shorter than its seal says does not match it
            for name in ("A", "1B", "1T"):
                seal = json.loads((self.folder / f"{name}.done.json").read_text())
                fits = (sha((self.folder / f"{name}.requests").read_bytes()) == seal["requests"]
                        and sha((self.folder / f"{name}.fold").read_bytes()) == seal["outputs"][f"{name}.fold"])
                short = (self.folder / f"{name}.requests").read_bytes().count(self.CHUNKS[3].encode()) == 0
                self.assertEqual(fits, f"{name}.done.json" in written or not short)
            steps.append(written)
            for path in self.folder.iterdir():
                path.unlink()
            self.folder.rmdir()
        self.assertEqual(steps[-1], ["A.done.json", "1B.done.json", "1T.done.json"])

    def test_what_cannot_be_cut_is_refused(self):
        self.write(self.CHUNKS)
        for kept in (0, 4, 5):
            with self.assertRaisesRegex(JobError, "only be cut to some of its chunks"):
                cut_passes(self.folder, NAMES, kept, lambda: None)
        (self.folder / "1B.fold").write_bytes(b"1\n" * 3)
        with self.assertRaisesRegex(JobError, "1B.fold has fewer rows than its requests"):
            cut_passes(self.folder, NAMES, 2, lambda: None)
        with open(self.folder / "1B.requests", "ab") as torn:
            torn.write(b"000000000769\tB")
        with self.assertRaisesRegex(JobError, "ends inside a row"):
            levels_room._rows_before(self.folder / "1B.requests", b"000000000999", lambda: None)

    def test_a_stop_is_seen_while_the_files_are_read(self):
        self.write(self.CHUNKS)

        def check():
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            cut_passes(self.folder, NAMES, 2, check)
        self.assertEqual(len((self.folder / "A.requests").read_bytes().splitlines()), 5 * (1 + 2 + 3 + 4))


class small_blocks:
    """levels_room reads its files `size` bytes at a time."""

    def __init__(self, size):
        self.size = size

    def __enter__(self):
        size, real = self.size, open

        class Reader:
            def __init__(self, handle):
                self.handle = handle

            def __enter__(self):
                return self

            def __exit__(self, *exception):
                self.handle.close()

            def read(self, wanted):
                return self.handle.read(min(wanted, size))
        self.patch = patch.object(levels_room, "open", lambda path, mode: Reader(real(path, mode)), create=True)
        self.patch.start()

    def __exit__(self, *exception):
        self.patch.stop()


if __name__ == "__main__":
    unittest.main()
