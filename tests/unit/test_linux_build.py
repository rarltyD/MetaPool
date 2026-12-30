import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
spec = importlib.util.spec_from_file_location("linux_builder", ROOT / "scripts/build_linux_engines.py")
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


class LinuxBuildTests(unittest.TestCase):
    def test_version_id_rejects_path_escape(self):
        for value in ("../other", "C:\\bad", "/tmp/test", "bad/name", "", ".hidden"):
            with self.assertRaises(argparse.ArgumentTypeError):
                builder.build_id(value)
        self.assertEqual(builder.build_id("1.10.3-mem-lengths-v1-linux-gcc13"),
                         "1.10.3-mem-lengths-v1-linux-gcc13")

    def test_ldd_captures_soname_and_loader_without_vdso(self):
        dependencies = builder.parse_ldd("\tlinux-vdso.so.1 (0x0000abcd)\n"
                                         "\tlibz.so.1 => /usr/lib/libz.so.1 (0x0000abcd)\n"
                                         "\t/lib64/ld-linux-x86-64.so.2 (0x0000abcd)\n")
        self.assertEqual(set(dependencies), {"libz.so.1", "ld-linux-x86-64.so.2"})
        self.assertEqual(dependencies["libz.so.1"], Path("/usr/lib/libz.so.1").resolve())

    def test_missing_or_unrecognized_dependencies_fail(self):
        for text in ("libz.so.1 => not found\n", "statically linked\n", "", "unrecognized dependency\n"):
            with self.assertRaises(ValueError):
                builder.parse_ldd(text)

    def test_only_locked_normalized_files_enter_build_tree(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / "vendor/kaiju-1.10.3"
            values = {"src/makefile": b"all:\r\n\ttrue\r\n", "src/bwt/Makefile": b"all:\n\ttrue\n"}
            for name, data in values.items():
                path = base / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            (base / "src/old.o").write_bytes(b"old binary")
            lock = {"files_sha256_lf": {name: hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()
                                        for name, data in values.items()}}
            with patch.object(builder, "ROOT", root):
                copied = builder.copy_source(lock, root / "work/source")
                self.assertEqual(copied, lock["files_sha256_lf"])
                self.assertFalse((root / "work/source/src/old.o").exists())
                self.assertEqual((root / "work/source/src/makefile").read_bytes(), b"all:\n\ttrue\n")
                (base / "src/makefile").write_bytes(b"changed")
                with self.assertRaisesRegex(ValueError, "changed while copying"):
                    builder.copy_source(lock, root / "work/source2")

    def test_patch_sha_mismatch_fails_before_git(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            patches = root / "patches/kaiju"
            patches.mkdir(parents=True)
            (patches / "test.patch").write_bytes(b"unexpected patch")
            (patches / "test.json").write_text(json.dumps({"patch_sha256": "0" * 64}), encoding="utf-8")
            with patch.object(builder, "ROOT", root), patch.object(builder, "run") as run:
                with self.assertRaisesRegex(ValueError, "Patch SHA-256"):
                    builder.apply_patchset("test", root / "work/source", [], {})
                run.assert_not_called()

    def test_corresponding_source_archive_excludes_objects_and_is_deterministic(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "LICENSE").write_bytes(b"license\n")
            (root / "kaiju.cpp").write_bytes(b"int main() {}\n")
            (root / "kaiju.o").write_bytes(b"compiled object")
            builder.source_archive(root, ["kaiju.cpp", "LICENSE"], root / "first.tar.gz")
            builder.source_archive(root, ["LICENSE", "kaiju.cpp"], root / "second.tar.gz")
            self.assertEqual((root / "first.tar.gz").read_bytes(), (root / "second.tar.gz").read_bytes())
            with tarfile.open(root / "first.tar.gz") as archive:
                self.assertEqual(archive.getnames(), ["kaiju-source/LICENSE", "kaiju-source/kaiju.cpp"])
                self.assertEqual(archive.extractfile("kaiju-source/kaiju.cpp").read(), b"int main() {}\n")


if __name__ == "__main__":
    unittest.main()
