"""The deletion of a test's folder waits for another program that looks into it, and only so long."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import patient_folders

HOLD = "import sys, time; held = open(sys.argv[1]); print('held', flush=True); time.sleep(float(sys.argv[2]))"


@unittest.skipUnless(os.name == "nt", "only Windows refuses to delete an open file")
class PatientFolderTests(unittest.TestCase):
    def test_a_file_another_program_holds_for_a_moment_does_not_fail_the_test(self):
        folder = tempfile.TemporaryDirectory()
        path = Path(folder.name) / "err.txt"
        path.write_bytes(b"")
        with subprocess.Popen([sys.executable, "-I", "-c", HOLD, str(path), "0.5"], stdout=subprocess.PIPE) as other:
            self.assertEqual(other.stdout.readline().strip(), b"held")
            with self.assertRaises(PermissionError):
                path.unlink()                       # so it is held indeed
            folder.cleanup()
        self.assertFalse(os.path.exists(folder.name))

    def test_a_file_left_open_still_fails_the_test(self):
        folder = tempfile.TemporaryDirectory()
        with (Path(folder.name) / "left_open.txt").open("wb"):
            began = time.monotonic()
            with mock.patch.object(patient_folders, "SECONDS", 0.2), self.assertRaises(PermissionError):
                folder.cleanup()
            self.assertGreaterEqual(time.monotonic() - began, 0.2)
        folder.cleanup()
        self.assertFalse(os.path.exists(folder.name))


if __name__ == "__main__":
    unittest.main()
