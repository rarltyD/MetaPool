"""A failed Windows mirror must not lose native completion or unrelated history.

The transport here supplies completed, pinned fixture bundles. These tests check
the desktop recovery contract; real WSL export/search preservation is exercised
separately by the acceptance harness.
"""
import copy
from collections import Counter
import errno
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from metapool.platform import wsl_client
from metapool.platform.wsl_client import COMMIT, WslClientError, WslJobController

from test_wsl_client import WorkspaceTestDirectory, bundle, write_json


class WslCacheRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.workspace = WorkspaceTestDirectory()
        self.addCleanup(self.workspace.cleanup)
        self.root = Path(self.workspace.name)
        self.config = {
            "schema_version": 1, "distribution": "Explicit recovery fixture",
            "user": "root", "linux_root": "/root/metapool-wsl-runtime-v1",
            "python": "/usr/bin/python3", "worker_module": "metapool.runtime.wsl_worker",
            "runtime_id": "tiny-runtime", "runtime_fingerprint": "1" * 64,
            "worker_manifest_sha256": "2" * 64,
        }
        write_json(self.root / "wsl-worker.json", self.config)
        self.native = {}
        for run_id in ("tiny-job", "tiny-other"):
            source = self.root / ("native-" + run_id)
            self.native[run_id] = (source, bundle(source, run_id=run_id))
        self.calls, self.mappings, self.clients = [], {}, []
        self.addCleanup(self.close_clients)
        outer = self

        class Transport:
            error = None
            stderr_tail = b""

            def __init__(self, argv, **kwargs):
                self.argv = argv

            def close(self, **kwargs):
                return {"worker_exit_confirmed": True}

            def request(self, operation, arguments=None, **kwargs):
                arguments = arguments or {}
                outer.calls.append((operation, copy.deepcopy(arguments)))
                if operation == "hello":
                    return {
                        "protocol_version": 1, "runtime_id": "tiny-runtime",
                        "fingerprint": "1" * 64, "worker_manifest_sha256": "2" * 64,
                        "upstream_commit": COMMIT, "distribution": outer.config["distribution"],
                        "linux_root": outer.config["linux_root"], "user": 0,
                    }
                if operation == "catalog":
                    return {"engines": {}, "databases": {}}
                if operation == "list_runs":
                    return {"runs": [copy.deepcopy(receipt["state"])
                                     for _, receipt in outer.native.values()], "next_cursor": None}
                if operation in {"execute", "status"}:
                    state = copy.deepcopy(outer.native[arguments["run_id"]][1]["state"])
                    value = {"run_id": arguments["run_id"], "state": state}
                    return SimpleNamespace(wait=lambda: value) if kwargs.get("wait") is False else value
                if operation == "export_results":
                    source, receipt = outer.native[arguments["run_id"]]
                    shutil.copytree(source, outer.mappings[arguments["destination"]], dirs_exist_ok=True)
                    return copy.deepcopy(receipt)
                raise AssertionError("Unexpected native operation: " + operation)

        self.transport = Transport

    def close_clients(self):
        for client in self.clients:
            client.close()

    def controller(self):
        def mapper(path):
            mapped = "/mnt/c/recovery-fixture/" + str(len(self.mappings))
            self.mappings[mapped] = Path(path)
            return mapped
        client = WslJobController(self.root, transport_factory=self.transport, path_mapper=mapper)
        self.clients.append(client)
        with patch.object(wsl_client.shutil, "which", return_value="wsl.exe"):
            client.connect()
        return client

    def exports(self):
        return sum(operation == "export_results" for operation, _ in self.calls)

    def assert_retryable(self, record):
        self.assertEqual(record["state"], "failed")
        self.assertEqual(record["native_state"], "completed")
        self.assertTrue(record["can_resume"])
        self.assertFalse(record["result_available_locally"])
        self.assertIsNone(record["result_path"])
        self.assertTrue(record.get("error"))

    def files(self, root):
        return {path.relative_to(root).as_posix(): path.read_bytes()
                for path in root.rglob("*") if path.is_file()}

    def test_corrupt_receipt_does_not_hide_other_history_or_move_bad_bytes(self):
        original = self.controller()
        original.execute("tiny-job")
        receipt = original.cache_root / "receipts/tiny-job.json"
        receipt.write_bytes(b'{"interrupted":')
        before = self.files(original.cache_root / "tiny-job")
        exports = self.exports()
        fresh = self.controller()
        records = {row["run_id"]: row for row in fresh.refresh_runs()}
        self.assertEqual(set(records), {"tiny-job", "tiny-other"})
        self.assert_retryable(records["tiny-job"])
        self.assertEqual(records["tiny-other"]["state"], "completed")
        self.assertEqual(receipt.read_bytes(), b'{"interrupted":')
        self.assertEqual(self.files(original.cache_root / "tiny-job"), before)
        self.assertEqual(self.exports(), exports, "History must never export or rerun a job")
        self.assertFalse(list(fresh.cache_root.glob(".quarantine-*")))

    def test_changed_published_artifact_clears_old_verified_view(self):
        client = self.controller()
        result = client.execute("tiny-job")
        result.write_bytes(b"TEST artifact\n")
        client.refresh_runs()
        self.assert_retryable(client.load("tiny-job"))
        with self.assertRaises(WslClientError):
            client.result_view(result)

    def test_removed_bundle_and_receipt_drop_stale_view_then_fetch_again(self):
        client = self.controller()
        result = client.execute("tiny-job")
        local = client.cache_root / "tiny-job"
        self.assertEqual(local.resolve().parent, client.cache_root.resolve())
        shutil.rmtree(local)
        (client.cache_root / "receipts/tiny-job.json").unlink()
        client.refresh_runs()
        record = client.load("tiny-job")
        self.assertEqual(record["state"], "completed")
        self.assertFalse(record["result_available_locally"])
        self.assertIsNone(record["result_path"])
        with self.assertRaises(WslClientError):
            client.result_view(result)
        exports = self.exports()
        client.execute("tiny-job")
        self.assertEqual(self.exports(), exports + 1)
        self.assertTrue(result.is_file())
        self.assertFalse(list(client.cache_root.glob(".quarantine-*")))

    def test_incomplete_directory_without_either_receipt_is_preserved_and_retried(self):
        client = self.controller()
        incomplete = client.cache_root / "tiny-job"
        incomplete.mkdir(parents=True)
        (incomplete / "partial.txt").write_bytes(b"untrusted incomplete bytes\n")
        client.refresh_runs()
        self.assert_retryable(client.load("tiny-job"))
        exports = self.exports()
        result = client.execute("tiny-job")
        self.assertEqual(self.exports(), exports + 1)
        self.assertEqual(result.read_bytes(), b"test artifact\n")
        preserved = list(client.cache_root.glob(".quarantine-tiny-job-*"))
        self.assertEqual(len(preserved), 1)
        self.assertIn(b"untrusted incomplete bytes\n",
                      [path.read_bytes() for path in preserved[0].rglob("*") if path.is_file()])

    def test_explicit_retry_preserves_bad_bundle_and_receipt_then_exports_clean_copy(self):
        client = self.controller()
        result = client.execute("tiny-job")
        result.write_bytes(b"TEST artifact\n")
        receipt_path = client.cache_root / "receipts/tiny-job.json"
        receipt_path.write_bytes(b"broken receipt retained\n")
        old_files = self.files(client.cache_root / "tiny-job")
        client.refresh_runs()
        exports = self.exports()
        result = client.execute("tiny-job")
        self.assertEqual(self.exports(), exports + 1)
        self.assertEqual(result.read_bytes(), b"test artifact\n")
        self.assertEqual(client.load("tiny-job")["state"], "completed")
        preserved = list(client.cache_root.glob(".quarantine-tiny-job-*"))
        self.assertEqual(len(preserved), 1, "Invalid bytes need one private, fresh quarantine")
        quarantined_bytes = Counter(path.read_bytes() for path in preserved[0].rglob("*") if path.is_file())
        expected_bytes = Counter(old_files.values())
        expected_bytes[b"broken receipt retained\n"] += 1
        for content, count in expected_bytes.items():
            self.assertGreaterEqual(quarantined_bytes[content], count,
                                    "Keep every old file, including repeated identical contents")
        self.assertTrue(all(operation not in {"create", "preflight", "inspect"}
                            for operation, _ in self.calls))

    def test_quarantine_refusal_preserves_bad_files_and_does_not_export(self):
        client = self.controller()
        result = client.execute("tiny-job")
        result.write_bytes(b"TEST artifact\n")
        before = self.files(client.cache_root / "tiny-job")
        client.refresh_runs()
        exports = self.exports()
        with patch.object(client, "_isolate_invalid_mirror", side_effect=PermissionError("Windows rename lock")):
            with self.assertRaises(PermissionError):
                client.execute("tiny-job")
        self.assertEqual(self.exports(), exports)
        self.assertEqual(self.files(client.cache_root / "tiny-job"), before)
        self.assert_retryable(client.load("tiny-job"))

    def test_exported_receipt_cannot_reference_an_external_file(self):
        client = self.controller()
        result = client.execute("tiny-job")
        external = self.root / "outside-cache.txt"
        external.write_bytes(b"outside original\n")
        receipt_path = client.cache_root / "receipts/tiny-job.json"
        mirror = json.loads(receipt_path.read_text(encoding="utf-8"))
        mirror["receipt"]["inventory"]["../outside-cache.txt"] = {
            "sha256": "0" * 64, "size_bytes": external.stat().st_size,
        }
        write_json(receipt_path, mirror)
        client.refresh_runs()
        self.assert_retryable(client.load("tiny-job"))
        client.execute("tiny-job")
        self.assertEqual(external.read_bytes(), b"outside original\n")
        self.assertTrue(result.is_file())

    def test_unsafe_alias_detection_stops_retry_without_export_or_external_move(self):
        client = self.controller()
        result = client.execute("tiny-job")
        result.write_bytes(b"TEST artifact\n")
        client.refresh_runs()
        exports = self.exports()
        old = self.files(client.cache_root / "tiny-job")
        real = Path.is_symlink
        suspect = client.cache_root / "tiny-job"
        def aliased(path):
            return path == suspect or real(path)
        # This unit test supplies the OS alias predicate; the real filesystem
        # junction/symlink boundary belongs to the Windows acceptance harness.
        with patch.object(Path, "is_symlink", aliased):
            with self.assertRaises((WslClientError, ValueError)):
                client.execute("tiny-job")
        self.assertEqual(self.exports(), exports)
        self.assertEqual(self.files(client.cache_root / "tiny-job"), old)

    def test_postpublication_receipt_enospc_recovers_without_new_export(self):
        client = self.controller()
        write = wsl_client.atomic_json
        def full(path, value):
            if Path(path).parent == client.cache_root / "receipts":
                raise OSError(errno.ENOSPC, "injected receipt disk full")
            return write(path, value)
        with patch.object(wsl_client, "atomic_json", side_effect=full):
            with self.assertRaises(OSError) as raised:
                client.execute("tiny-job")
        self.assertEqual(raised.exception.errno, errno.ENOSPC)
        self.assertTrue((client.cache_root / "tiny-job/results/completion.json").is_file())
        self.assertFalse((client.cache_root / "receipts/tiny-job.json").exists())
        exports = self.exports()
        fresh = self.controller()
        fresh.refresh_runs()
        record = fresh.load("tiny-job")
        self.assertEqual(record["state"], "completed")
        self.assertTrue(record["result_available_locally"])
        self.assertTrue(Path(record["result_path"]).is_file())
        fresh.execute("tiny-job")
        self.assertEqual(self.exports(), exports)


if __name__ == "__main__":
    unittest.main()
