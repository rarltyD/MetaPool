"""Path spelling and complete result-cache I/O beyond Win32 MAX_PATH.

The fixture transport does not run Kaiju. It verifies that desktop ownership,
byte checks, receipt publication and recovery retain their existing contract
at long paths; native equivalence is tested by separate WSL acceptance runs.
"""

import copy
import json
import os
from pathlib import Path
import shutil
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from metapool.core.winpaths import (_windows_io_string, _windows_public_string,
                                    io_path, public_path)
from metapool.engines.kaiju.registry import sha256_file
from metapool.platform.wsl_client import (COMMIT, WslClientError, WslJobController,
                                        verify_result_bundle)

from test_wsl_client import WorkspaceTestDirectory, bundle, write_json


class WindowsPathSpellingTests(unittest.TestCase):
    def test_drive_prefix_round_trip_preserves_unicode_spaces(self):
        ordinary = "C:\\Users\\Биолог\\Meta Pool\\reads.fna"
        self.assertEqual(_windows_io_string(ordinary), "\\\\?\\" + ordinary)
        self.assertEqual(_windows_public_string(_windows_io_string(ordinary)), ordinary)

    def test_unc_prefix_round_trip_and_idempotence(self):
        ordinary = "\\\\server\\share\\Meta Pool\\report.html"
        extended = "\\\\?\\UNC\\server\\share\\Meta Pool\\report.html"
        self.assertEqual(_windows_io_string(ordinary), extended)
        self.assertEqual(_windows_public_string(extended), ordinary)
        self.assertEqual(_windows_io_string(extended), extended)

    def test_io_spelling_normalizes_parent_components_before_prefix(self):
        self.assertEqual(_windows_io_string("C:\\data\\old\\..\\reads.fna"),
                         "\\\\?\\C:\\data\\reads.fna")

    def test_opaque_devices_and_incomplete_extended_paths_are_refused(self):
        for path in ("\\\\?\\GLOBALROOT\\Device\\HarddiskVolume1\\file",
                     "\\\\.\\PhysicalDrive0", "\\??\\C:\\file",
                     "\\\\?\\Volume{123}\\file", "\\\\?\\C:relative",
                     "\\\\?\\UNC\\server"):
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    _windows_public_string(path)
                with self.assertRaises(ValueError):
                    _windows_io_string(path)

    def test_pure_converter_requires_an_absolute_drive_or_complete_unc_share(self):
        for path in ("relative\\reads.fna", "C:reads.fna", "\\reads.fna", "\\\\server"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                _windows_io_string(path)

    def test_public_and_io_forms_refer_to_same_workspace(self):
        ordinary = Path.cwd().resolve()
        extended = io_path(ordinary)
        self.assertEqual(public_path(extended), ordinary)
        self.assertEqual(io_path(extended), extended)
        self.assertEqual(extended.resolve(), extended)
        if os.name == "nt":
            self.assertTrue(str(extended).startswith("\\\\?\\"))
        else:
            self.assertEqual(extended, ordinary)


class LongPathCacheTests(unittest.TestCase):
    def setUp(self):
        self.workspace = WorkspaceTestDirectory()
        self.addCleanup(self.cleanup_workspace)
        # long enough wherever the checkout is (a short root such as D:\a\MetaPool on CI
        # gave a project path under 260 characters); one name stays below Windows' 255
        base = Path(self.workspace.name).resolve() / ("a" * 70)
        tail = max(70, min(200, 290 - len(str(base))))
        self.project = public_path(io_path(base / ("b" * tail)).resolve())
        io_path(self.project).mkdir(parents=True)
        self.config = {
            "schema_version": 1, "distribution": "Explicit long-path fixture", "user": "root",
            "linux_root": "/root/metapool-wsl-runtime-v1", "python": "/usr/bin/python3",
            "worker_module": "metapool.runtime.wsl_worker", "runtime_id": "tiny-runtime",
            "runtime_fingerprint": "1" * 64, "worker_manifest_sha256": "2" * 64,
        }
        write_json(io_path(self.project / "wsl-worker.json"), self.config)
        self.source = io_path(self.project / "reads.fna")
        self.source.write_bytes(b">r\nACGT\n")
        self.native = io_path(Path(self.workspace.name) / "native-bundle")
        self.receipt = bundle(self.native)
        self.calls, self.mappings, self.clients = [], {}, []
        self.addCleanup(self.close_clients)
        outer = self

        class Transport:
            error = None
            stderr_tail = b""

            def __init__(self, argv, **kwargs):
                pass

            def close(self, **kwargs):
                return {"worker_exit_confirmed": True}

            def request(self, operation, arguments=None, **kwargs):
                arguments = arguments or {}
                outer.calls.append((operation, copy.deepcopy(arguments)))
                if operation == "hello":
                    return {
                        "protocol_version": 1, "runtime_id": "tiny-runtime", "fingerprint": "1" * 64,
                        "worker_manifest_sha256": "2" * 64, "upstream_commit": COMMIT,
                        "distribution": outer.config["distribution"], "linux_root": outer.config["linux_root"],
                        "user": 0, "capabilities": ["bounded_export_cache_v1"], "export_channel_nonce": "d" * 64,
                    }
                if operation == "register_export_cache":
                    marker = outer.clients[-1]._export_session["marker"]
                    if not marker.is_file():
                        raise AssertionError("The worker registration needs the complete local marker")
                    return {key: arguments[key] for key in ("cache_root", "runtime_id", "nonce", "marker_sha256")}
                if operation in {"execute", "status"}:
                    value = {"run_id": "tiny-job", "state": copy.deepcopy(outer.receipt["state"])}
                    return SimpleNamespace(wait=lambda: value) if kwargs.get("wait") is False else value
                if operation == "export_results":
                    shutil.copytree(outer.native, outer.mappings[arguments["destination"]], dirs_exist_ok=True)
                    return copy.deepcopy(outer.receipt)
                if operation == "list_runs":
                    return {"runs": [copy.deepcopy(outer.receipt["state"])], "next_cursor": None}
                raise AssertionError(operation)

        self.transport = Transport

    def cleanup_workspace(self):
        target = io_path(self.workspace.path).resolve()
        if (public_path(target).parent != self.workspace.parent.resolve()
                or not target.name.startswith("case-")):
            raise RuntimeError("Long-path fixture cleanup escaped its workspace")
        shutil.rmtree(target)

    def close_clients(self):
        for client in self.clients:
            client.close()

    def controller(self):
        def mapper(path):
            self.assertFalse(str(path).startswith("\\\\?\\"), "WSL never receives a device prefix")
            mapped = "/mnt/c/fixture/" + public_path(path).as_posix().replace(":", "") .lstrip("/")
            self.mappings[mapped] = io_path(path)
            return mapped
        client = WslJobController(self.project, transport_factory=self.transport, path_mapper=mapper)
        self.clients.append(client)
        with patch.object(client, "_prefix", return_value=["wsl.exe"]):
            client.connect()
        return client

    def test_long_cache_receipt_reopen_and_quarantine_preserve_bytes(self):
        before = {path.relative_to(self.native).as_posix(): sha256_file(path)
                  for path in self.native.rglob("*") if path.is_file()}
        client = self.controller()
        result = client.execute("tiny-job")
        self.assertGreater(len(str(public_path(result))), 260)
        self.assertEqual(result.read_bytes(), b"test artifact\n")
        self.assertEqual(client.result_view(public_path(result)), client.result_view(result))
        receipt = client.cache_root / "receipts/tiny-job.json"
        self.assertGreater(len(str(public_path(receipt))), 260)
        self.assertTrue(receipt.is_file(), "Atomic JSON publication must finish at the long path")
        exports = sum(operation == "export_results" for operation, _ in self.calls)
        fresh = self.controller()
        fresh.refresh_runs()
        self.assertEqual(fresh.execute("tiny-job"), result)
        self.assertEqual(sum(operation == "export_results" for operation, _ in self.calls), exports)
        receipt.write_bytes(b"broken receipt retained\n")
        fresh.refresh_runs()
        self.assertTrue(fresh.load("tiny-job")["can_resume"])
        self.assertEqual(fresh.execute("tiny-job"), result)
        quarantines = list(client.cache_root.glob(".quarantine-tiny-job-*"))
        self.assertEqual(len(quarantines), 1)
        self.assertEqual((quarantines[0] / "receipt.json").read_bytes(), b"broken receipt retained\n")
        self.assertEqual((quarantines[0] / "bundle/results/classification.tsv").read_bytes(), b"test artifact\n")
        self.assertGreater(len(str(public_path(quarantines[0] / "bundle/results/classification.tsv"))), 260)
        self.assertEqual(before, {path.relative_to(self.native).as_posix(): sha256_file(path)
                                  for path in self.native.rglob("*") if path.is_file()})
        markers = [controller._export_session["marker"] for controller in self.clients]
        self.close_clients()
        self.assertTrue(all(not marker.exists() for marker in markers))

    def test_long_input_origin_remains_ordinary_and_bytes_are_rechecked(self):
        client = self.controller()
        pin = client._input_pin(public_path(self.source))
        self.assertGreater(len(pin["origin"]), 260)
        self.assertEqual(pin["origin"], str(public_path(self.source)))
        imported = dict(pin, source_path=pin["path"])
        client._check_input_receipts({"input1": pin, "input2": None}, {"input1": imported, "input2": None})
        self.source.write_bytes(b">r\nTGCA\n")
        with self.assertRaisesRegex(WslClientError, "Original selected input changed"):
            client._check_input_receipts({"input1": pin, "input2": None}, {"input1": imported, "input2": None})

    def test_long_alias_predicate_is_checked_on_io_spelling(self):
        client = self.controller()
        suspect = client.cache_root / "a-junction"
        observed = []
        def junction(path):
            observed.append(path)
            return path == suspect
        with patch.object(Path, "is_junction", junction, create=True):
            with self.assertRaisesRegex(WslClientError, "junction"):
                client._reject_redirects(public_path(suspect))
        self.assertIn(suspect, observed)

    def test_short_root_uses_io_prefix_before_long_descendants_are_added(self):
        project = self.workspace.path.resolve()
        client = WslJobController(project, config_path=self.project / "wsl-worker.json")
        self.clients.append(client)
        self.assertEqual(public_path(client.cache_root),
                         project / "work/wsl-client" / self.config["runtime_id"])
        if os.name == "nt":
            self.assertTrue(str(client.cache_root).startswith("\\\\?\\"))

    def test_bundle_verification_rejects_long_root_and_nested_junction_before_reading(self):
        client = self.controller()
        root = client.execute("tiny-job").parents[1]
        kwargs = {"run_id": "tiny-job", "runtime_id": "tiny-runtime",
                  "linux_root": self.config["linux_root"],
                  "runtime_fingerprint": self.config["runtime_fingerprint"],
                  "worker_manifest_sha256": self.config["worker_manifest_sha256"]}
        self.assertEqual(verify_result_bundle(public_path(root), self.receipt, **kwargs)
                         ["native_state"]["state"], "completed")
        for suspect in (root, root / "results/report"):
            observed = []
            def junction(path):
                observed.append(path)
                return path == suspect
            with self.subTest(path=suspect), patch.object(Path, "is_junction", junction, create=True):
                with self.assertRaises(WslClientError):
                    verify_result_bundle(public_path(root), self.receipt, **kwargs)
            self.assertIn(suspect, observed)


if __name__ == "__main__":
    unittest.main()
