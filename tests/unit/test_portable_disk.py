"""The MetaPool Linux disk carried between PCs (scripts/portable_disk.py)."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
import portable_disk as disk  # noqa: E402
from metapool.platform.wsl_client import load_worker_config  # noqa: E402
from metapool.runtime.wsl_worker import canonical_hash  # noqa: E402


class PortableDiskTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    @unittest.skipUnless(os.name == "nt", "Windows' own paths")
    def test_registered_disk_is_found_by_its_folder_in_any_spelling(self):
        systems = disk.registered_systems(lambda: [("MetaPool-Ubuntu-24.04", "\\\\?\\G:\\MetaPool\\wsl"),
                                                   ("Ubuntu", "C:\\Users\\u\\AppData\\Local\\wsl\\{x}")])
        self.assertEqual(systems["MetaPool-Ubuntu-24.04"], Path("G:\\MetaPool\\wsl"))
        self.assertEqual(disk.system_of_disk(Path("g:\\metapool\\WSL\\ext4.vhdx"), systems), "MetaPool-Ubuntu-24.04")
        self.assertIsNone(disk.system_of_disk(Path("H:\\MetaPool\\wsl\\ext4.vhdx"), systems))
        self.assertEqual(disk.registered_systems(lambda: (_ for _ in ()).throw(OSError())), {})

    @unittest.skipUnless(os.name == "nt", "Windows' own paths")
    def test_a_disk_mounted_without_a_drive_letter_is_not_taken_for_a_missing_one(self):
        r"""Shortened, \\?\Volume{...}\MetaPool\wsl is a relative path that exists nowhere, and the registration
        would look gone while its disk is there: that is the one case in which --unregister deletes the disk."""
        guid = "\\\\?\\Volume{d41d8cd9-0000-0000-0000-000000000000}\\MetaPool\\wsl"
        systems = disk.registered_systems(lambda: [("MetaPool-Ubuntu-24.04", guid), ("Other", "\\\\?\\G:\\w")])
        self.assertEqual(str(systems["MetaPool-Ubuntu-24.04"]), guid)
        self.assertEqual(str(systems["Other"]), "G:\\w")
        self.assertTrue(systems["MetaPool-Ubuntu-24.04"].is_absolute())
        self.assertEqual(disk.system_of_disk(Path(guid + "\\ext4.vhdx"), systems), "MetaPool-Ubuntu-24.04")

    def test_the_disk_on_the_drive_of_this_folder(self):
        drive = self.root / "drive"
        app = drive / "MetaPool-1.0"
        app.mkdir(parents=True)
        with self.assertRaisesRegex(FileNotFoundError, "found: none"):
            disk._find_under(drive)
        nested = drive / "MetaPool" / "wsl" / "MetaPool-Ubuntu-24.04"
        nested.mkdir(parents=True)
        (nested / "ext4.vhdx").write_bytes(b"x")
        self.assertEqual(disk._find_under(drive), (nested / "ext4.vhdx").resolve())
        (drive / "MetaPool" / "wsl" / "ext4.vhdx").write_bytes(b"x")  # the installer's --location layout first
        self.assertEqual(disk._find_under(drive), (drive / "MetaPool" / "wsl" / "ext4.vhdx").resolve())
        (drive / "MetaPool" / "wsl" / "ext4.vhdx").unlink()
        other = drive / "MetaPool" / "wsl" / "Other"
        other.mkdir()
        (other / "ext4.vhdx").write_bytes(b"x")
        with self.assertRaisesRegex(FileNotFoundError, "Expected one"):
            disk._find_under(drive)
        self.assertEqual(disk.find_disk(app, nested), (nested / "ext4.vhdx").resolve())
        self.assertEqual(disk.find_disk(app, nested / "ext4.vhdx"), (nested / "ext4.vhdx").resolve())
        with self.assertRaises(FileNotFoundError):
            disk.find_disk(app, drive / "nothing.vhdx")

    def test_configuration_rebuilt_from_the_runtime_manifest(self):
        home = "/home/metapool"
        linux_root = home + "/metapool-wsl-runtime-v3"
        manifest = {"schema_version": 1, "runtime_id": "metapool-wsl-" + "a" * 32, "distribution": "MetaPool-SSD",
                    "identity": {"username": "metapool", "uid": 1000, "home": home},
                    "python_runtime": {"python_launch_path": linux_root + "/runtime/python/launch-python"},
                    "files_sha256": {}}
        raw = json.dumps(manifest).encode()
        config = disk.config_from_manifest(json.loads(raw), hashlib.sha256(raw).hexdigest(), linux_root)
        self.assertEqual(config["runtime_fingerprint"], canonical_hash(manifest))
        self.assertEqual((config["distribution"], config["linux_root"], config["user"]),
                         ("MetaPool-SSD", linux_root, "metapool"))
        path = self.root / "config.json"
        path.write_text(json.dumps(config))
        self.assertEqual(load_worker_config(path), config)  # the window accepts it

    def test_same_source_means_every_src_file_equal(self):
        app = self.root / "app"
        (app / "src" / "metapool").mkdir(parents=True)
        (app / "src" / "metapool" / "__init__.py").write_bytes(b"x = 1\n")
        (app / "src" / "metapool" / "__pycache__").mkdir()
        (app / "src" / "metapool" / "__pycache__" / "c.py").write_text("ignored")
        pins = {"src/metapool/__init__.py": hashlib.sha256(b"x = 1\n").hexdigest(), "fixtures/tiny/a": "0" * 64}
        self.assertTrue(disk.same_source({"files_sha256": pins}, app))
        self.assertFalse(disk.same_source({"files_sha256": {**pins, "src/metapool/new.py": "0" * 64}}, app))
        (app / "src" / "metapool" / "__init__.py").write_bytes(b"x = 2\n")
        self.assertFalse(disk.same_source({"files_sha256": pins}, app))
        self.assertFalse(disk.same_source({}, app))

    @unittest.skipUnless(os.name == "nt", "Windows file sharing")
    def test_released_only_when_nobody_holds_the_file(self):
        path = self.root / "ext4.vhdx"
        path.write_bytes(b"x")
        self.assertTrue(disk.released(path))
        with path.open("rb"):
            self.assertFalse(disk.released(path))
        self.assertFalse(disk.released(self.root / "missing.vhdx"))


if __name__ == "__main__":
    unittest.main()
