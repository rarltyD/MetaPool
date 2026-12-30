import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from metapool.platform.wsl_installation import activate_worker_config, list_worker_configs, remember_worker_config
from metapool.runtime.store import atomic_json


def config(identifier):
    return {"schema_version": 1, "distribution": "MetaPool-test", "user": "root",
            "linux_root": "/root/metapool-wsl-runtime-" + identifier, "python": "/usr/bin/python3",
            "worker_module": "metapool.runtime.wsl_worker", "runtime_id": identifier,
            "runtime_fingerprint": "1" * 64, "worker_manifest_sha256": "2" * 64}


class WslInstallationTests(unittest.TestCase):
    def test_activation_preserves_exact_previous_receipt_and_existing_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            old = dict(config("runtime-old"), label="своя подпись")
            raw = (json.dumps(old, ensure_ascii=False, indent=4) + "\n").encode("utf-8")
            (root / "wsl-worker.json").write_bytes(raw)
            selected = root / "candidate.json"
            atomic_json(selected, config("runtime-new"))
            before = selected.read_bytes()
            activate_worker_config(root, selected)
            self.assertEqual((root / "wsl-workers/runtime-old.json").read_bytes(), raw)
            self.assertEqual(selected.read_bytes(), before)
            self.assertEqual(json.loads((root / "wsl-worker.json").read_text())["runtime_id"], "runtime-new")
            self.assertEqual({item["config"]["runtime_id"] for item in list_worker_configs(root)}, {"runtime-old", "runtime-new"})

    def test_a_damaged_saved_version_is_named(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "wsl-workers").mkdir()
            atomic_json(root / "wsl-worker.json", config("runtime-new"))
            for wrong in ('{"schema_version": 1', '{"schema_version": 1}'):
                (root / "wsl-workers" / "runtime-old.json").write_text(wrong, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "runtime-old.json in the folder wsl-workers: "):
                    list_worker_configs(root)

    def test_runtime_id_collision_never_replaces_pinned_version(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selected = root / "candidate.json"
            atomic_json(selected, config("runtime-one"))
            saved = remember_worker_config(root, selected)
            original = saved.read_bytes()
            changed = dict(config("runtime-one"), python="/other/python3")
            atomic_json(selected, changed)
            with self.assertRaises(FileExistsError):
                remember_worker_config(root, selected)
            self.assertEqual(saved.read_bytes(), original)

    def test_failed_activation_keeps_previous_active_bytes_and_both_versions(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            atomic_json(root / "wsl-worker.json", config("runtime-old"))
            before = (root / "wsl-worker.json").read_bytes()
            candidate = root / "candidate.json"
            atomic_json(candidate, config("runtime-new"))
            with patch("metapool.platform.wsl_installation.atomic_json", side_effect=PermissionError("locked")):
                with self.assertRaises(PermissionError):
                    activate_worker_config(root, candidate)
            self.assertEqual((root / "wsl-worker.json").read_bytes(), before)
            self.assertEqual({path.stem for path in (root / "wsl-workers").glob("*.json")}, {"runtime-old", "runtime-new"})

    def test_rename_race_with_other_runtime_content_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "candidate.json"
            atomic_json(source, config("runtime-one"))
            other = dict(config("runtime-one"), python="/old/python3")
            def race(_, target):
                target.write_text(json.dumps(other), encoding="utf-8")
                raise FileExistsError("competitor")
            with patch("metapool.platform.wsl_installation.publish_directory", side_effect=race):
                with self.assertRaises(FileExistsError):
                    remember_worker_config(root, source)
            self.assertEqual(json.loads((root / "wsl-workers/runtime-one.json").read_text()), other)
            self.assertFalse(list((root / "wsl-workers").glob("*.tmp")))


if __name__ == "__main__":
    unittest.main()
