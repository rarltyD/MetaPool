"""Windows publication failures must neither lose output nor hide cancellation."""
from pathlib import Path
import errno
import os
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from metapool.core import files
from metapool.core.files import publish_directory, rename_new


class RenameNewTests(unittest.TestCase):
    """A finished folder never takes the place of anything, an empty folder included, on Windows, on Linux and on a filesystem
    of Linux that cannot promise it."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.stage, self.target = self.root / "staging", self.root / "published"
        self.stage.mkdir()
        (self.stage / "result").write_text("complete")

    def systems(self):
        """This system as it is; Linux whose filesystem refuses the promise; a system whose library does not have it."""
        yield "this system", patch.object(files, "RETRY_DELAYS", files.RETRY_DELAYS)
        plain = SimpleNamespace(name="posix", path=os.path, rename=os.rename, strerror=os.strerror)
        for name, error in (("a drive of Windows in WSL", OSError(errno.EINVAL, "Invalid argument")), ("no renameat2", RuntimeError("no renameat2"))):
            both = patch.multiple(files, os=plain, _linux_rename_new=Mock(side_effect=error))
            yield name, both

    def test_a_free_name_is_given(self):
        for number, (name, system) in enumerate(self.systems()):
            stage, target = self.root / f"staging-{number}", self.root / f"published-{number}"
            stage.mkdir()
            (stage / "result").write_text("complete")
            with self.subTest(name), system:
                rename_new(stage, target)
                self.assertEqual(([path.name for path in target.iterdir()], stage.exists()), (["result"], False))

    def test_a_name_that_is_taken_is_left_to_its_owner(self):
        full, empty, file = self.root / "full", self.root / "empty", self.root / "file"
        full.mkdir()
        empty.mkdir()
        (full / "theirs").write_text("theirs")
        file.write_text("theirs")
        for name, system in self.systems():
            for target in (full, empty, file):
                with self.subTest(name, target=target.name), system, self.assertRaises(FileExistsError):
                    rename_new(self.stage, target)
        self.assertEqual([path.name for path in full.iterdir()], ["theirs"])
        self.assertEqual(list(empty.iterdir()), [])
        self.assertEqual(file.read_text(), "theirs")
        self.assertEqual((self.stage / "result").read_text(), "complete")

    def test_a_folder_made_in_this_very_instant(self):
        """After the look and before the rename: Linux says «not empty», and that is a taken name too."""
        plain = SimpleNamespace(name="posix", path=os.path, strerror=os.strerror,
                                rename=Mock(side_effect=OSError(errno.ENOTEMPTY, "Directory not empty")))
        with patch.multiple(files, os=plain, _linux_rename_new=Mock(side_effect=OSError(errno.EINVAL, "Invalid argument"))), \
                self.assertRaises(FileExistsError):
            rename_new(self.stage, self.target)

    def test_any_other_refusal_is_said_as_it_is(self):
        plain = SimpleNamespace(name="posix", path=os.path, strerror=os.strerror, rename=Mock())
        with patch.multiple(files, os=plain, _linux_rename_new=Mock(side_effect=OSError(errno.ENOSPC, "no room"))), \
                self.assertRaisesRegex(OSError, "no room"):
            rename_new(self.stage, self.target)
        plain.rename.assert_not_called()


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.stage = self.root / "staging"
        self.stage.mkdir()
        (self.stage / "result").write_text("complete")
        self.target = self.root / "published"

    def refusal(self):
        error = PermissionError("brief Windows scanner/file lock")
        error.winerror = 5
        return error

    def windows(self):
        # Do not mutate global os.name: pathlib must keep the host's path class.
        return patch("metapool.core.files.os", SimpleNamespace(name="nt"))

    def test_brief_windows_lock_retries_without_changing_artifacts(self):
        original = Path.rename
        calls = 0
        def rename(source, target):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise self.refusal()
            return original(source, target)
        with self.windows(), patch.object(Path, "rename", rename), patch("metapool.core.files.time.sleep"):
            publish_directory(self.stage, self.target)
        self.assertEqual((self.target / "result").read_text(), "complete")
        self.assertEqual(calls, 2)

    def test_persistent_refusal_and_cancellation_do_not_publish(self):
        with self.windows(), patch.object(Path, "rename", side_effect=self.refusal()), patch("metapool.core.files.time.sleep"):
            with self.assertRaises(PermissionError):
                publish_directory(self.stage, self.target)
            calls = 0
            def cancel():
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise RuntimeError("cancelled before publication")
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                publish_directory(self.stage, self.target, check_cancelled=cancel)
        self.assertFalse(self.target.exists())
        self.assertEqual((self.stage / "result").read_text(), "complete")

    def test_existing_version_is_never_replaced(self):
        self.target.mkdir()
        (self.target / "result").write_text("old complete")
        with self.assertRaises(FileExistsError):
            publish_directory(self.stage, self.target)
        self.assertEqual((self.target / "result").read_text(), "old complete")

    def test_linux_unsupported_filesystem_never_falls_back_to_plain_rename(self):
        from metapool.core.files import _linux_rename_new
        import ctypes
        calls = []
        def rename(*args):
            calls.append(args)
            ctypes.set_errno(errno.EINVAL)
            return -1
        proxy = SimpleNamespace(name="posix", fsencode=os.fsencode, strerror=os.strerror)
        with patch("metapool.core.files.sys.platform", "linux"), \
                patch("metapool.core.files.os", proxy), \
                patch("metapool.core.files.ctypes.CDLL", return_value=SimpleNamespace(renameat2=rename)), \
                patch.object(Path, "rename") as plain:
            with self.assertRaises(OSError) as caught:
                publish_directory(self.stage, self.target)
            self.assertEqual(caught.exception.errno, errno.EINVAL)
            plain.assert_not_called()
        self.assertEqual(calls, [(-100, os.fsencode(self.stage), -100, os.fsencode(self.target), 1)])
        self.assertFalse(self.target.exists())
        self.assertEqual((self.stage / "result").read_text(), "complete")

    def test_linux_missing_renameat2_fails_closed(self):
        proxy = SimpleNamespace(name="posix", fsencode=os.fsencode, strerror=os.strerror)
        with patch("metapool.core.files.sys.platform", "linux"), \
                patch("metapool.core.files.os", proxy), \
                patch("metapool.core.files.ctypes.CDLL", return_value=SimpleNamespace()), \
                patch.object(Path, "rename") as plain:
            with self.assertRaisesRegex(RuntimeError, "renameat2"):
                publish_directory(self.stage, self.target)
            plain.assert_not_called()
        self.assertFalse(self.target.exists())

    def test_publication_requires_sibling_directories(self):
        other = self.root / "another-parent"
        with self.assertRaisesRegex(ValueError, "sibling"):
            publish_directory(self.stage, other / "published")
        self.assertTrue(self.stage.exists())


if __name__ == "__main__":
    unittest.main()
