"""Portable result-delivery ownership; this suite does not certify Kaiju results."""
import copy
import hashlib
import json
from pathlib import Path, PurePosixPath
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from metapool.engines.kaiju.registry import sha256_file
from metapool.platform.wsl_client import COMMIT, WslClientError, WslJobController
from metapool.runtime.store import atomic_json
from metapool.runtime.wsl_worker import (WorkerError, WorkerService, export_cache_marker, mapped_local_directory)

NONCE = "a" * 64
CHANNEL_NONCE = "d" * 64
IDENTITY = {"username": "metapool", "uid": 1000, "home": "/home/metapool"}
LINUX_ROOT = "/home/metapool/metapool-wsl-runtime-v6"
MAPPED_CACHE = "/mnt/c/Portable MetaPool/work/wsl-client/runtime-v6"


def registration():
    value = {"cache_root": MAPPED_CACHE, "nonce": NONCE, "channel_nonce": CHANNEL_NONCE, "runtime_id": "runtime-v6",
             "runtime_fingerprint": "1" * 64, "worker_manifest_sha256": "2" * 64, "linux_root": LINUX_ROOT}
    value["marker_sha256"] = hashlib.sha256(export_cache_marker(value)).hexdigest()
    return value


class WorkerCacheTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        self.cache = self.root / "portable/work/wsl-client/runtime-v6"
        self.cache.mkdir(parents=True)
        self.marker = self.cache / (".metapool-export-session-" + NONCE + ".json")
        self.arguments = registration()
        self.marker.write_bytes(export_cache_marker(self.arguments))
        runtime = SimpleNamespace(root=Path(LINUX_ROOT), registry=None, execution_context={},
            data={"runtime_id": "runtime-v6", "identity": IDENTITY, "windows_project_mount": "/mnt/c/Original source"},
            fingerprint="1" * 64, manifest_hash="2" * 64, verify=lambda: None)
        self.service = WorkerService(runtime, controller_factory=lambda *a, **k: SimpleNamespace())
        # The service runs with POSIX path spelling even when its isolated
        # filesystem checks are exercised by this Windows unit suite.
        self.service.root = PurePosixPath(LINUX_ROOT)
        self.service._export_channel_nonce = CHANNEL_NONCE
        source = self.root / "native-job"
        (source / "results").mkdir(parents=True)
        result = source / "results/classification.tsv"
        result.write_bytes(b"U\tmp000000000001\t0\n")
        inventory = {"results/classification.tsv": {"sha256": sha256_file(result), "size_bytes": result.stat().st_size}}
        completion = source / "results/completion.json"
        completion.write_bytes(b"{}\n")
        inventory["results/completion.json"] = {"sha256": sha256_file(completion), "size_bytes": completion.stat().st_size}
        self.service.completed_inventory = MagicMock(return_value=(
            {"run_id": "run1", "state": "completed"}, source, inventory, {"manifest_sha256": "3" * 64}))
        self.mapper = patch("metapool.runtime.wsl_worker.mapped_local_directory", side_effect=self.map_directory)
        self.mapper.start()

    def tearDown(self):
        self.mapper.stop()
        self.temporary.cleanup()

    def map_directory(self, value):
        if value == MAPPED_CACHE:
            return self.cache
        if value.startswith(MAPPED_CACHE + "/"):
            return self.cache / value[len(MAPPED_CACHE) + 1:]
        # Synthetic paths still exercise the real lexical guard before mapping.
        with patch("metapool.runtime.wsl_worker.mapped_local_directory", wraps=mapped_local_directory):
            mapped_local_directory(value)
        return self.root / "outside"

    def register(self, arguments=None):
        return self.service.dispatch("register_export_cache", arguments or self.arguments)

    def stage(self, name=".run1.transfer-" + "b" * 32):
        path = self.cache / name
        path.mkdir(parents=True)
        return path, MAPPED_CACHE + "/" + name

    def test_portable_cache_registration_and_private_result_delivery(self):
        before = copy.deepcopy(self.service.runtime.data)
        receipt = self.register()
        self.assertEqual(receipt["cache_root"], MAPPED_CACHE)
        stage, destination = self.stage()
        exported = self.service.export_results("run1", destination)
        self.assertEqual((stage / "results/classification.tsv").read_bytes(), b"U\tmp000000000001\t0\n")
        self.assertEqual(exported["runtime_id"], "runtime-v6")
        self.assertEqual(self.service.runtime.data, before, "Delivery registration must not retarget native jobs")

    def test_new_worker_requires_registration_before_any_export(self):
        _, destination = self.stage()
        with self.assertRaisesRegex(WorkerError, "registration"):
            self.service.export_results("run1", destination)
        self.service.completed_inventory.assert_not_called()

    def test_marker_nonce_bytes_and_size_are_checked_before_registration(self):
        for marker in (b"{}\n", export_cache_marker(dict(self.arguments, nonce="c" * 64)),
                       export_cache_marker(self.arguments) + b"extra"):
            self.marker.write_bytes(marker)
            with self.subTest(marker=marker[:20]), self.assertRaisesRegex(WorkerError, "marker changed"):
                self.register()
            self.assertIsNone(self.service._export_registration)

    def test_registration_must_pin_runtime_root_manifest_fingerprint_and_nonce(self):
        for key, value in (("runtime_id", "another"), ("runtime_fingerprint", "0" * 64),
                           ("worker_manifest_sha256", "0" * 64), ("linux_root", "/root/runtime"),
                           ("nonce", "../bad"), ("channel_nonce", "e" * 64), ("marker_sha256", "0" * 64)):
            with self.subTest(key=key), self.assertRaises(WorkerError):
                self.register(dict(self.arguments, **{key: value}))
        self.assertIsNone(self.service._export_registration)

    def test_stale_marker_cannot_authorize_another_worker_channel(self):
        self.service._export_channel_nonce = "e" * 64
        with self.assertRaisesRegex(WorkerError, "another pinned worker runtime"):
            self.register()
        self.assertIsNone(self.service._export_registration)

    def test_cache_suffix_and_channel_rebinding_are_refused(self):
        for cache in ("/mnt/c/arbitrary", "/mnt/c/work/wsl-client/another-runtime"):
            value = dict(self.arguments, cache_root=cache)
            value["marker_sha256"] = hashlib.sha256(export_cache_marker(value)).hexdigest()
            with self.subTest(cache=cache), self.assertRaisesRegex(WorkerError, "cache must end"):
                self.register(value)
        self.register()
        self.assertEqual(self.register()["nonce"], NONCE, "Exact registration retry is safe")
        changed = dict(self.arguments, nonce="c" * 64)
        changed["marker_sha256"] = hashlib.sha256(export_cache_marker(changed)).hexdigest()
        with self.assertRaisesRegex(WorkerError, "already bound"):
            self.register(changed)

    def test_cache_parent_symlink_and_marker_symlink_are_refused(self):
        for name in ("portable", self.marker.name):
            with patch.object(Path, "is_symlink", lambda candidate: candidate.name == name):
                with self.subTest(name=name), self.assertRaisesRegex(WorkerError, "symbolic link"):
                    self.register()

    def test_private_staging_requires_direct_sibling_random_name_empty_directory(self):
        self.register()
        for name in ("run1", ".run2.transfer-" + "b" * 32, ".run1.transfer-known", "nested/.run1.transfer-" + "b" * 32):
            _, destination = self.stage(name)
            with self.subTest(name=name), self.assertRaisesRegex(WorkerError, "private incoming"):
                self.service.export_results("run1", destination)
        stage, destination = self.stage()
        (stage / "keep.txt").write_bytes(b"user data")
        with self.assertRaisesRegex(WorkerError, "private incoming"):
            self.service.export_results("run1", destination)
        self.assertEqual((stage / "keep.txt").read_bytes(), b"user data")
        self.service.completed_inventory.assert_not_called()

    def test_registration_tells_the_jobs_where_the_window_copies_their_results(self):
        # Greedy by levels keeps room for that copy on the drive of the Linux disk
        self.assertIsNone(getattr(self.service.controller, "delivery", None))
        self.register()
        self.assertEqual(self.service.controller.delivery, self.cache)

    def test_a_copy_the_drive_cannot_hold_is_refused_before_its_first_byte(self):
        # a full drive under ext4.vhdx would turn Linux read-only; the result stays in
        # Linux and Resume copies it once there is room
        from metapool.platform.disk import FLOOR
        from metapool.runtime import wsl_worker
        self.register()
        pins = self.service.completed_inventory()[2].values()
        # the bytes, a block and an entry per file, and the receipt
        size = sum(pin["size_bytes"] for pin in pins) + len(pins) * wsl_worker.EXPORT_FILE_OVERHEAD             + wsl_worker.EXPORT_RECEIPT_RESERVE
        for free, refused in ((FLOOR + size - 1, True), (FLOOR + size, False)):
            stage, destination = self.stage(".run1.transfer-" + ("c" if refused else "d") * 32)
            usage = SimpleNamespace(total=10 * FLOOR, used=0, free=free)
            with self.subTest(free=free), patch.object(wsl_worker.shutil, "disk_usage", return_value=usage):
                if refused:
                    with self.assertRaises(WorkerError) as error:
                        self.service.export_results("run1", destination)
                    self.assertTrue(str(error.exception).startswith("The results of this analysis take 0.0 GiB"))
                    # after the window was restarted, Show result copies them too
                    self.assertIn("press “Resume” or “Show result” to copy them", str(error.exception))
                    self.assertEqual(list(stage.iterdir()), [])
                else:
                    self.service.export_results("run1", destination)
                    self.assertTrue((stage / "results/classification.tsv").is_file())

    def test_room_taken_while_the_copy_runs_stops_it_before_the_next_file(self):
        # the drive is shared with everything else Windows writes during a long copy
        from metapool.platform.disk import FLOOR
        from metapool.runtime import wsl_worker
        self.register()
        stage, destination = self.stage()
        roomy, full = SimpleNamespace(total=0, used=0, free=100 * FLOOR), SimpleNamespace(total=0, used=0, free=FLOOR)
        with patch.object(wsl_worker.shutil, "disk_usage", side_effect=[roomy, full]):
            with self.assertRaisesRegex(WorkerError, "The results of this analysis take"):
                self.service.export_results("run1", destination)
        self.assertEqual([path.name for path in stage.rglob("*") if path.is_file()], ["classification.tsv"])

    def test_room_taken_inside_a_large_file_stops_its_copy(self):
        # a long file is not copied on one look at the drive; every half second the
        # rest of it and the files after it must still leave the floor free
        from metapool.platform.disk import FLOOR, GUARD_SECONDS
        from metapool.runtime import wsl_worker
        target = self.root / "target"
        target.mkdir()
        output = target / "big.tsv"
        output.write_bytes(b"x" * 3000)
        expected, later = {"size_bytes": 10 * 1024 * 1024}, [{"size_bytes": 5}]
        rest = (expected["size_bytes"] - 3000) + 5 + 2 * wsl_worker.EXPORT_FILE_OVERHEAD + wsl_worker.EXPORT_RECEIPT_RESERVE
        for free, refused in ((FLOOR + rest - 1, True), (FLOOR + rest, False)):
            usage = SimpleNamespace(total=0, used=0, free=free)
            clock = [0.0, GUARD_SECONDS / 5, GUARD_SECONDS * 2]
            with self.subTest(free=free), patch.object(wsl_worker.time, "monotonic", side_effect=clock), \
                    patch.object(wsl_worker.shutil, "disk_usage", return_value=usage) as disk:
                check = self.service._export_check(target, output, expected, later)
                check()                       # within the half second: the drive is not asked
                disk.assert_not_called()
                if refused:
                    with self.assertRaisesRegex(WorkerError, "The results of this analysis take"):
                        check()
                else:
                    check()
                disk.assert_called_once()

    def test_changed_or_removed_marker_blocks_later_exports(self):
        self.register()
        _, destination = self.stage()
        self.marker.write_bytes(b"changed")
        with self.assertRaisesRegex(WorkerError, "marker changed"):
            self.service.export_results("run1", destination)
        self.marker.unlink()
        with self.assertRaisesRegex(WorkerError, "absent"):
            self.service.export_results("run1", destination)
        self.service.completed_inventory.assert_not_called()


class LexicalMappedPathTests(unittest.TestCase):
    def test_mapped_paths_refuse_unc_native_linux_traversal_and_aliases(self):
        mapped_local_directory(MAPPED_CACHE)
        for value in ("/root/outputs", "//server/share", "C:\\outputs", "/mnt/c/foo/../work", "/mnt/c//work",
                      "/mnt/c/./work", "/mnt/c/work/", "/mnt/c/work\n", "/mnt/C/work"):
            with self.subTest(value=value), self.assertRaises(WorkerError):
                mapped_local_directory(value)


class ClientCacheTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        self.config = {"schema_version": 1, "distribution": "Chosen distro", "user": "metapool", "identity": IDENTITY,
            "linux_root": LINUX_ROOT, "python": LINUX_ROOT + "/runtime/python/launch-python",
            "worker_module": "metapool.runtime.wsl_worker", "runtime_id": "runtime-v6",
            "runtime_fingerprint": "1" * 64, "worker_manifest_sha256": "2" * 64}
        atomic_json(self.root / "wsl-worker.json", self.config)
        self.calls = []
        self.marker = None
        self.bad_receipt = False
        self.capabilities = ["bounded_export_cache_v1"]
        outer = self
        class Transport:
            error = None
            stderr_tail = b""
            def close(self, **kwargs):
                return {"worker_exit_confirmed": True}
            def request(self, operation, arguments=None, **kwargs):
                outer.calls.append(operation)
                if operation == "hello":
                    return {"protocol_version": 1, "runtime_id": "runtime-v6", "fingerprint": "1" * 64,
                        "worker_manifest_sha256": "2" * 64, "upstream_commit": COMMIT, "distribution": "Chosen distro",
                        "linux_root": LINUX_ROOT, "user": 1000, "identity": IDENTITY, "capabilities": outer.capabilities,
                        "export_channel_nonce": CHANNEL_NONCE}
                if operation == "register_export_cache":
                    outer.marker = outer.root / "work/wsl-client/runtime-v6" / (".metapool-export-session-" + arguments["nonce"] + ".json")
                    self_marker = outer.marker.read_bytes()
                    if self_marker != export_cache_marker(arguments):
                        raise AssertionError("Client and worker marker formats differ")
                    expected = {name: arguments[name] for name in ("cache_root", "runtime_id", "nonce", "marker_sha256")}
                    if outer.bad_receipt:
                        expected["nonce"] = "0" * 64
                    return expected
                raise AssertionError(operation)
        self.transport = Transport()
        self.client = WslJobController(self.root, transport_factory=lambda *a, **k: self.transport,
                                       path_mapper=lambda path: MAPPED_CACHE)

    def tearDown(self):
        self.client.close()
        self.temporary.cleanup()

    def connect(self):
        with patch.object(self.client, "_prefix", return_value=["wsl.exe"]), \
                patch.object(self.client, "_rpc", side_effect=AssertionError("Connect registration must not recurse")):
            return self.client.connect()

    def test_connect_registers_once_with_exact_marker_pins_and_cleans_own_marker(self):
        self.connect()
        self.assertTrue(self.marker.is_file())
        self.connect()
        self.assertEqual(self.calls, ["hello", "register_export_cache"])
        self.client.close()
        self.assertFalse(self.marker.exists())

    def test_invalid_registration_receipt_cannot_complete_connection(self):
        self.bad_receipt = True
        with self.assertRaisesRegex(WslClientError, "receipt differs"):
            self.connect()
        self.assertIsNone(self.client._hello)
        self.assertFalse(self.marker.exists())

    def test_old_worker_without_capability_never_registers_or_creates_marker(self):
        self.capabilities = []
        self.connect()
        self.assertEqual(self.calls, ["hello"])
        self.assertFalse(self.client.cache_root.exists())

    def test_changed_marker_is_never_deleted_as_someone_elses_file(self):
        self.connect()
        self.marker.write_bytes(b"changed marker")
        self.client.close()
        self.assertEqual(self.marker.read_bytes(), b"changed marker")

    def test_windows_cache_parent_junction_is_refused_before_register(self):
        with patch.object(Path, "is_junction", lambda candidate: candidate.name == "work", create=True):
            with self.assertRaisesRegex(WslClientError, "junction"):
                self.connect()
        self.assertEqual(self.calls, ["hello"])

    def test_wrong_mapped_cache_runtime_suffix_is_refused_before_marker(self):
        self.client.path_mapper = lambda path: "/mnt/c/arbitrary"
        with self.assertRaisesRegex(WslClientError, "private runtime"):
            self.connect()
        self.assertEqual(self.calls, ["hello"])
        self.assertIsNone(self.client._export_session)


if __name__ == "__main__":
    unittest.main()
