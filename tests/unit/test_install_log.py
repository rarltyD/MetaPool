"""Each installer run gets its own work/install-<time> folder, also within one second."""
import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
import install_new_pc  # noqa: E402


class InstallLogFolderTests(unittest.TestCase):
    def test_runs_in_the_same_second_get_their_own_folders(self):
        # the disk rehearsal: a refused --attach and its retry with --replace-missing in one second
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder) / "work"
            names = [install_new_pc.new_log_folder(work, "20261119-214506").name for _ in range(3)]
            self.assertEqual(names, ["install-20261119-214506", "install-20261119-214506-2",
                                     "install-20261119-214506-3"])
            self.assertTrue(all((work / name).is_dir() for name in names))
            self.assertRegex(install_new_pc.new_log_folder(work).name, r"^install-\d{8}-\d{6}(-\d+)?$")


class MemoryAdviceTests(unittest.TestCase):
    """The installer also warns when .wslconfig leaves Windows too little."""
    GIB = 1024 ** 3

    def advice(self, windows_gib, linux_gib):
        return install_new_pc.memory_advice(int(windows_gib * self.GIB), int(linux_gib * self.GIB))

    def test_the_powerful_pc_with_all_its_memory_given_to_linux_is_warned(self):
        found = self.advice(255.9, 251.6)  # memory=256GB on 256 GB: what its kernel log showed
        self.assertEqual(found["kind"], "less")
        self.assertIn("Windows keeps only ~4 GiB beside it", found["lines"][1])
        self.assertIn("memory=220GB", found["lines"][1])  # the same 86 % as the advice to give more

    def test_the_advised_settings_and_the_default_half_are_not_warned(self):
        for windows, linux in ((255.9, 219.6),  # memory=224GB
                               (255.9, 232.0),  # memory=236GB
                               (15.7, 11.8),  # a 16 GB laptop, about 75 %
                               (63.8, 54.0)):  # memory=58GB on 64 GB
            with self.subTest(windows=windows, linux=linux):
                self.assertEqual(self.advice(windows, linux)["kind"], "ok")

    def test_a_small_pc_close_to_its_limit_is_warned_and_one_with_little_linux_is_told_to_give_more(self):
        self.assertEqual(self.advice(15.7, 14.9)["kind"], "less")  # memory=15GB on 16 GB: under 1 GiB left
        more = self.advice(255.9, 127.9)  # WSL's default half
        self.assertEqual(more["kind"], "more")
        self.assertEqual(more["lines"][1], "    To give it more (one nr_euk part needs ~112 GiB): in "
                                           "%USERPROFILE%\\.wslconfig write\n      [wsl2]\n      memory=220GB\n"
                                           "    then `wsl --shutdown` and open MetaPool again.")
        self.assertEqual(install_new_pc.memory_advice(0, 8 * self.GIB)["kind"], "unknown")


class MemoryNoteTests(unittest.TestCase):
    """An update says how much memory Linux has, as a first installation and --attach do."""

    def args(self):
        return SimpleNamespace(distribution="MetaPool-Ubuntu-24.04", update=True, attach=None, detach=False)

    def test_a_memory_that_cannot_be_read_is_said_and_does_not_fail_the_run(self):
        summary = {}
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(install_new_pc, "run", side_effect=install_new_pc.InstallError("Step memory failed")), \
                mock.patch.object(install_new_pc, "say") as said:
            install_new_pc.memory_note(self.args(), SimpleNamespace(executable="wsl.exe"), Path(folder), summary)
        self.assertIn("error", summary["memory"])
        self.assertTrue(any("could not be read" in call.args[0] for call in said.call_args_list))

    @unittest.skipUnless(os.name == "nt", "the installer runs on Windows only")
    def test_update_says_the_memory_after_a_successful_update_only(self):
        for code, expected in ((0, 1), (1, 0)):
            with self.subTest(update_exit=code), tempfile.TemporaryDirectory() as folder, \
                    mock.patch.object(sys, "argv", ["install_new_pc.py", "--update"]), \
                    mock.patch.object(install_new_pc, "only_installer"), \
                    mock.patch.object(install_new_pc, "new_log_folder", return_value=Path(folder)), \
                    mock.patch.object(install_new_pc, "probe_wsl", return_value=SimpleNamespace(
                        installed=True, distributions=[install_new_pc.DISTRIBUTION], executable="wsl.exe")), \
                    mock.patch.object(install_new_pc, "update", return_value=code), \
                    mock.patch.object(install_new_pc, "memory_note") as note, \
                    mock.patch.object(install_new_pc, "say"):
                self.assertEqual(install_new_pc.main(), code)
                self.assertEqual(note.call_count, expected)

    @unittest.skipUnless(os.name == "nt", "the installer runs on Windows only")
    def test_the_steps_are_counted_by_what_the_run_does(self):
        """An update and an attached disk began with «1/5» and went on with «2/4»."""
        for argv, first in ((["--update"], "1/4"), (["--attach"], "1/4"), (["--detach"], "1/3"), ([], "1/5")):
            with self.subTest(argv=argv), tempfile.TemporaryDirectory() as folder, \
                    mock.patch.object(sys, "argv", ["install_new_pc.py", *argv]), \
                    mock.patch.object(install_new_pc, "only_installer"), \
                    mock.patch.object(install_new_pc, "new_log_folder", return_value=Path(folder)), \
                    mock.patch.object(install_new_pc, "probe_wsl", return_value=SimpleNamespace(
                        installed=True, distributions=[install_new_pc.DISTRIBUTION], executable="wsl.exe")), \
                    mock.patch.object(install_new_pc, "update", return_value=0), \
                    mock.patch.object(install_new_pc, "attach", return_value=0), \
                    mock.patch.object(install_new_pc, "detach", return_value=0), \
                    mock.patch.object(install_new_pc, "memory_note"), \
                    mock.patch.object(install_new_pc, "say") as said, \
                    contextlib.redirect_stdout(io.StringIO()):
                install_new_pc.main()      # a new installation stops at «already exists»: the first line is what counts
                self.assertEqual(said.call_args_list[0].args[0], first + " Checking WSL…")


if __name__ == "__main__":
    unittest.main()
