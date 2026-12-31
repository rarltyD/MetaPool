"""Copies of results in the making: claimed while their maker lives, deleted once it is dead (platform/unfinished.py)."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)
from metapool.core.winpaths import io_path
from metapool.platform import unfinished
from metapool.platform.unfinished import claimed, claims_of, sweep

ROOT = Path(__file__).resolve().parents[2]
# another process: claims a folder, fills it, says so, and waits to be told to end — or is killed
MAKER = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from metapool.platform.unfinished import claimed
with claimed(Path(sys.argv[2]), Path(sys.argv[3])) as folder:
    (folder / "results").mkdir(parents=True)
    (folder / "results/classification.tsv").write_bytes(b"half")
    print("made", flush=True)
    sys.stdin.readline()
    folder.rename(folder.with_name("done"))
"""


class UnfinishedTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = io_path(Path(temporary.name).resolve())
        self.claims = claims_of(self.root)
        self.cache = self.root / "cache"
        self.cache.mkdir()

    def maker(self, folder: Path):
        process = subprocess.Popen([sys.executable, "-c", MAKER, str(ROOT / "src"), str(self.claims), str(folder)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(lambda: [process.kill(), process.wait(), process.stdin.close(), process.stdout.close()])
        self.assertEqual(process.stdout.readline().strip(), b"made")
        return process

    def left(self) -> list[str]:
        return sorted(path.name for path in self.claims.glob("*.claim"))

    def test_the_copy_of_a_killed_window_goes_and_that_of_a_living_one_stays(self):
        dead = self.root / "D" / (".MetaPool_run-1.partial-" + "a" * 12)
        alive = self.cache / (".run-2.transfer-" + "b" * 32)
        dead.parent.mkdir()
        killed, living = self.maker(dead), self.maker(alive)
        self.assertEqual(sweep(self.claims, [self.cache]), 0)                   # both live
        self.assertTrue(dead.is_dir() and alive.is_dir())
        killed.kill()
        killed.wait()
        self.assertEqual(sweep(self.claims, [self.cache]), 1)
        self.assertFalse(dead.exists())
        self.assertTrue((alive / "results/classification.tsv").is_file())
        self.assertEqual(self.left(), ["b" * 32 + ".claim"])
        living.stdin.write(b"\n")
        living.stdin.flush()
        self.assertEqual(living.wait(30), 0)
        self.assertEqual(self.left(), [])                                       # its claim went with it
        self.assertEqual(sweep(self.claims, [self.cache]), 0)
        self.assertTrue((self.cache / "done/results/classification.tsv").is_file())

    def test_only_folders_of_this_kind_are_ever_deleted(self):
        self.claims.mkdir(parents=True)
        precious = self.root / "my data"
        precious.mkdir()
        (precious / "reads.fq").write_bytes(b"@r1")
        other = self.root / (".run.transfer-" + "d" * 32)                       # the claim of other digits
        other.mkdir()
        for token, path in (("c" * 32, precious), ("e" * 32, other), ("f" * 32, Path(".x.transfer-" + "f" * 32))):
            (self.claims / (token + ".claim")).write_bytes(b"\0" + str(path).encode("utf-8"))
        (self.claims / ("0" * 32 + ".claim")).write_bytes(b"")
        self.assertEqual(sweep(self.claims, [self.root]), 0)
        self.assertTrue((precious / "reads.fq").is_file() and other.is_dir())
        self.assertEqual(self.left(), [])                                       # they name nothing that could be deleted

    def test_a_copy_nobody_claimed_goes_when_it_is_a_day_old(self):
        old, new = (self.cache / (f".run.transfer-{letter * 32}") for letter in "12")
        named = self.cache / ".run.transfer-known"
        for folder in (old, new, named):
            folder.mkdir()
            (folder / "x").write_bytes(b"x")
        yesterday = time.time() - 90000
        for folder in (old, named):
            os.utime(folder, (yesterday, yesterday))
        self.assertEqual(sweep(self.claims, [self.cache]), 1)
        self.assertEqual(sorted(path.name for path in self.cache.iterdir()), sorted([new.name, named.name]))

    def test_a_drive_that_is_not_here_keeps_its_claim(self):
        self.claims.mkdir(parents=True)
        away = self.root / "unplugged" / (".MetaPool_run.partial-" + "a" * 12)
        (self.claims / ("a" * 12 + ".claim")).write_bytes(b"\0" + str(away).encode("utf-8"))
        self.assertEqual(sweep(self.claims), 0)
        self.assertEqual(sweep(None), 0)
        self.assertEqual(self.left(), ["a" * 12 + ".claim"])
        away.mkdir(parents=True)                                                # plugged in again
        self.assertEqual(sweep(self.claims), 1)
        self.assertEqual((away.exists(), self.left()), (False, []))

    def test_a_folder_left_on_purpose_is_never_swept(self):
        """The reads are cleaned, only the folder's name could not be given: its place is said to the user."""
        folder = self.cache / (".bee.cleaning-" + "a" * 12)
        real, swept = unfinished._forget, []

        def slow(note):                             # the lock is gone, the claim not deleted yet
            swept.append(sweep(self.claims))
            real(note)

        with patch.object(unfinished, "_forget", side_effect=slow), self.assertRaises(KeyError):
            with claimed(self.claims, folder):
                folder.mkdir()
                raise KeyError
        self.assertEqual(swept[0], 0)
        self.assertTrue(folder.is_dir())
        self.assertEqual((sweep(self.claims), self.left()), (0, []))
        self.assertTrue(folder.is_dir())

    def test_a_claim_of_the_same_digits_is_left_alone(self):
        one, two = (self.cache / f".{name}.building-{'a' * 12}" for name in ("one", "two"))
        with claimed(self.claims, one):
            one.mkdir()
            with claimed(self.claims, two):
                two.mkdir()
            self.assertEqual(self.left(), ["a" * 12 + ".claim"])
            self.assertEqual(sweep(self.claims), 0)
            self.assertTrue(one.is_dir() and two.is_dir())

    def test_no_sweep_comes_between_a_claim_and_its_lock(self):
        folder = self.cache / (".run.transfer-" + "a" * 32)
        real, swept = unfinished.exclusive_file, []

        def slow(path, wait=0.0):
            if path.suffix == ".claim" and not swept:       # the claim is being made, its lock not taken yet
                thread = threading.Thread(target=lambda: swept.append(sweep(self.claims, [self.cache])))
                thread.start()
                thread.join(30)
            return real(path, wait)

        with patch.object(unfinished, "exclusive_file", side_effect=slow):
            with claimed(self.claims, folder):
                self.assertEqual(swept, [0])
                self.assertEqual(len(self.left()), 1)
                folder.mkdir()
                self.assertEqual(sweep(self.claims, [self.cache]), 0)
                self.assertTrue(folder.is_dir())
        self.assertEqual(self.left(), [])

    def test_without_a_claim_the_copy_is_made_all_the_same(self):
        self.claims.parent.mkdir(parents=True)
        self.claims.write_bytes(b"a file in place of the folder")
        folder = self.cache / (".run.transfer-" + "a" * 32)
        with claimed(self.claims, folder) as given:
            self.assertEqual(given, folder)
        with claimed(None, folder) as given:
            self.assertEqual(given, folder)
        self.assertEqual(sweep(self.claims, [self.cache]), 0)


if __name__ == "__main__":
    unittest.main()
