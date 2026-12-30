import json
import os
from pathlib import Path
import tempfile
import unittest

from metapool.core.models import KaijuProfile
from metapool.engines.kaiju.registry import EngineError, EngineRegistry, sha256_file


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.package = self.root / "1.10.3-test"
        self.package.mkdir()
        self.binary = self.package / "kaiju.exe"
        self.binary.write_bytes(b"binary fixture")
        self.manifest = {"schema_version": 1, "engine_name": "kaiju", "build_id": "1.10.3-test",
                         "upstream_version": "1.10.3",
                         "upstream_commit": "a36cd21d1c04d17a4f7e3744c17e8e8508e69e3b",
                         "build_kind": "upstream", "patchset": None,
                         "platform": "windows-native" if os.name == "nt" else "linux",
                         "adapter_protocol": "kaiju-dna-v1", "index_format": "kaiju-fmi-1.10.3",
                         "executables": {"kaiju": {"path": "kaiju.exe", "sha256": sha256_file(self.binary)}}}
        self.save()

    def save(self):
        (self.package / "engine.json").write_text(json.dumps(self.manifest), encoding="utf-8")

    def tearDown(self):
        self.directory.cleanup()

    def test_binary_and_manifest_cannot_silently_change_during_job(self):
        registry = EngineRegistry(self.root)
        pin = registry.pin("1.10.3-test")
        self.assertEqual(registry.list_builds(), ["1.10.3-test"])
        self.binary.write_bytes(b"replacement")
        with self.assertRaisesRegex(EngineError, "artifact changed"):
            pin.executable("kaiju")
        self.binary.write_bytes(b"binary fixture")
        self.manifest["upstream_version"] = "next"
        self.save()
        with self.assertRaisesRegex(EngineError, "manifest changed"):
            pin.verify()

    def test_required_patchset_cannot_be_replaced_by_upstream(self):
        pin = EngineRegistry(self.root).pin("1.10.3-test")
        with self.assertRaisesRegex(EngineError, "patchset"):
            pin.require(index_format="kaiju-fmi-1.10.3", required_patchset="full-ties-v1")
        with self.assertRaisesRegex(EngineError, "format"):
            pin.require(index_format="unknown-format")

    def test_manifest_rejects_path_traversal_and_unpinned_commit(self):
        self.manifest["upstream_commit"] = "unknown"
        self.save()
        with self.assertRaisesRegex(EngineError, "commit"):
            EngineRegistry(self.root).pin("1.10.3-test")
        self.manifest["upstream_commit"] = "a36cd21d1c04d17a4f7e3744c17e8e8508e69e3b"
        self.manifest["executables"]["kaiju"]["path"] = "../escape.exe"
        self.save()
        with self.assertRaisesRegex(EngineError, "escapes"):
            EngineRegistry(self.root).pin("1.10.3-test")

    def test_normal_profile_keeps_seg_and_positive_evalue(self):
        profile = KaijuProfile(mode="greedy")
        args = profile.arguments()
        self.assertIn("-x", args)
        self.assertEqual(args[args.index("-E") + 1], "0.01")
        with self.assertRaises(ValueError):
            KaijuProfile(max_evalue=0)

    def test_profile_rejects_silent_cli_integer_truncation(self):
        for key, value in (("min_length", 11.5), ("min_score", True), ("threads", "2"),
                           ("mismatches", 3.2), ("max_evalue", True), ("seg_filter", 1),
                           ("min_length", 1 << 32), ("threads", 1 << 31)):
            with self.assertRaises(ValueError):
                KaijuProfile(**{key: value})

    def adapter_params(self):
        for name in ("index.fmi", "nodes.dmp", "reads.fna"):
            (self.root / name).write_text("fixture", encoding="utf-8")
        return dict(index=self.root / "index.fmi", nodes=self.root / "nodes.dmp",
                    reads=self.root / "reads.fna", output=self.root / "output.tsv",
                    profile=KaijuProfile(mode="greedy"), log_prefix=self.root / "log")

if __name__ == "__main__":
    unittest.main()
