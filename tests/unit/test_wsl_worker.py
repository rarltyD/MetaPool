"""Boundary/lifecycle tests. Fake engines do not certify Kaiju equivalence."""
import gzip
import io
import json
from pathlib import Path
import queue
import shutil
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)
from metapool.core.models import RunState
from metapool.engines.kaiju.registry import EngineRegistry, sha256_file
from metapool.gui.contracts import ProgressEvent
from metapool.platform.process import ProcessCancelled
from metapool.runtime.jobs import JobController, JobError, JobSpec
from metapool.runtime.store import atomic_json
from metapool.runtime.jobs import MAX_BATCH_SAMPLES
from metapool.runtime.wsl_worker import (MAX_MESSAGE_BYTES, RuntimePin, WorkerError,
    MAX_HISTORY_BODY_BYTES,
    WorkerServer, WorkerService, decode_request, encode_message,
    system_fingerprint, validate_source_path)


def frame(operation, arguments=None, request_id="request1"):
    return encode_message({"protocol": 1, "id": request_id, "operation": operation,
                           "arguments": arguments or {}})


class ProtocolTests(unittest.TestCase):
    def test_closed_utf8_protocol_rejects_command_fields_nonfinite_and_duplicate_keys(self):
        self.assertEqual(decode_request(frame("hello"))["operation"], "hello")
        invalid = [b'{"protocol":1,"id":"x","operation":"hello","arguments":{},"argv":[]}\n',
                   b'{"protocol":1,"id":"x","operation":"hello","arguments":{"x":NaN}}\n',
                   b'{"protocol":1,"id":"x","id":"y","operation":"hello","arguments":{}}\n',
                   frame("hello").rstrip(b"\n"), b'\xff\n', b"x" * MAX_MESSAGE_BYTES + b"\n"]
        for raw in invalid:
            with self.subTest(raw=raw[:60]), self.assertRaises(WorkerError):
                decode_request(raw)

    def test_large_success_cannot_escape_output_bound(self):
        with self.assertRaisesRegex(WorkerError, "1 MiB"):
            encode_message({"payload": "я" * MAX_MESSAGE_BYTES})

    def test_the_largest_paired_batch_reply_fits_one_frame(self):
        # a create reply carries every input receipt: 64 KiB would not hold a paired
        # batch of ~40 samples with long user paths.
        folder = "C:\\Users\\user\\MetaPool тест\\1_прочтения\\длинное имя папки образцов\\"
        receipts = {"input1": None, "input2": None, "samples": []}
        for number in range(MAX_BATCH_SAMPLES):
            pair = {}
            for key in ("input1", "input2"):
                name = f"образец_{number:02d}_очень_длинное_имя_R{key[-1]}.fastq.gz"
                pair[key] = {"schema_version": 1, "import_id": "f" * 32, "file": name,
                             "native_path": "/home/metapool/metapool-wsl-runtime-v11/imports/" + "a" * 64 + "/" + name,
                             "path": "/home/metapool/metapool-wsl-runtime-v11/imports/" + "a" * 64 + "/" + name,
                             "source_path": "/mnt/c/Users/user/MetaPool тест/1_прочтения/" + name,
                             "origin": folder + name, "sha256": "b" * 64, "size_bytes": 12345678901}
            receipts["samples" if number else "input1"] = receipts["samples"] if number else pair["input1"]
            if number:
                receipts["samples"].append(pair)
            else:
                receipts["input2"] = pair["input2"]
        frame_bytes = encode_message({"protocol": 1, "id": "x", "type": "response", "ok": True,
                                      "result": {"run_id": "20261104-000000-" + "c" * 12, "state": {"state": "prepared"},
                                                 "input_receipts": receipts}})
        self.assertGreater(len(frame_bytes), 64 * 1024)

    def test_input_path_boundary_rejects_unc_native_linux_and_traversal_before_io(self):
        for path in (r"C:\reads.fna", "/root/secret.fna", "//server/share/reads.fna",
                     "/mnt/c/../secret.fna", "/mnt/c/reads\n.fna"):
            with self.subTest(path=path), self.assertRaises((WorkerError, FileNotFoundError)):
                validate_source_path(path)


class BatchSpecTests(unittest.TestCase):
    """Sample batches cross the Windows→WSL boundary with one receipt per file."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        runtime = SimpleNamespace(root=Path(self.temp.name).resolve(), execution_context={"runtime_id": "r1"}, registry=None)
        self.service = WorkerService(runtime)
        self.service._engine = lambda build_id: SimpleNamespace(build_id=build_id)
        self.service._import_input = lambda pin, **_: {"native_path": "/native/" + pin["path"], "origin": pin["path"]}
        self.raw = {"engine_build_id": "e1", "database_id": "db1", "input1": {"path": "a"},
                    "profile": {"mode": "mem"}, "mode": "monolithic", "memory_budget_mb": 1024}

    def tearDown(self):
        self.temp.cleanup()

    def spec(self, **extra):
        with patch("metapool.runtime.wsl_worker.DatabaseCatalog.pin", return_value=SimpleNamespace(db_id="db1")),                 patch.object(self.service.controller, "refuse_before_import"):
            return self.service._spec(dict(self.raw, **extra))

    def test_input_copies_no_unfinished_job_needs_are_swept(self):
        # never cleaned, imports/ would fill the disk.
        import os
        import time as clock
        root = Path(self.temp.name)
        done, kept, recent, unused = ("%064x" % n for n in range(1, 5))
        crash, theirs = ".importing-" + "c" * 32, ".importing-notes"      # its own, and a folder of somebody's
        for key in (done, kept, recent, unused, crash, theirs):
            (root / "imports" / key).mkdir(parents=True)
            (root / "imports" / key / "input.reads").write_text(">r\nACGT\n", encoding="utf-8")
        old = clock.time() - 3 * 86400
        for key in (done, kept, unused, crash, theirs):
            os.utime(root / "imports" / key, (old, old))
        for run, state, key in (("r1", "completed", done), ("r2", "cancelled", kept)):
            (root / "runs" / run).mkdir(parents=True)
            (root / "runs" / run / "state.json").write_text(json.dumps({"state": state}), encoding="utf-8")
            (root / "runs" / run / "manifest.json").write_text(json.dumps(
                {"inputs": {"input1": {"path": str(root / "imports" / key / "input.reads")}}}), encoding="utf-8")
        removed = self.service.sweep_imports()
        self.assertEqual(sorted(removed), sorted([done, unused, crash]))
        self.assertEqual(sorted(p.name for p in (root / "imports").iterdir()), sorted([kept, recent, theirs]))
        (root / "runs" / "r3").mkdir()
        (root / "runs" / "r3" / "state.json").write_text("{broken", encoding="utf-8")
        os.utime(root / "imports" / recent, (old, old))
        self.assertEqual(self.service.sweep_imports(), [])  # an unreadable run keeps everything

    def test_limits_refuse_before_any_input_is_copied(self):
        # a RAM limit refuses before tens of GB are copied into Linux.
        copied, seen = [], []
        self.service._import_input = lambda pin, **_: copied.append(pin)
        def refuse(memory, mode, database, engine, declared):
            seen.append(declared)
            raise JobError("The RAM limit 1.0 GiB is below what one database part needs")
        raw = dict(self.raw, input1={"path": "a", "size_bytes": 7}, input2={"path": "b", "size_bytes": 5},
                   samples=[{"input1": {"path": "c", "size_bytes": 11}, "input2": {"path": "d", "size_bytes": 13}}],
                   sample_labels=["A", "B"])
        with patch("metapool.runtime.wsl_worker.DatabaseCatalog.pin", return_value=SimpleNamespace(db_id="db1")),                 patch.object(self.service.controller, "refuse_before_import", side_effect=refuse):
            with self.assertRaisesRegex(JobError, "RAM limit"):
                self.service._spec(raw)
        self.assertEqual((copied, seen), ([], [36]))

    def test_batch_imports_every_sample_and_keeps_labels(self):
        spec, receipts = self.spec(samples=[{"input1": {"path": "b"}}, {"input1": {"path": "c"}}],
                                   sample_labels=["A.fq", "B.fq", "C.fq"])
        self.assertEqual(spec.extra_samples, (("/native/b", None), ("/native/c", None)))
        self.assertEqual(spec.sample_labels, ("A.fq", "B.fq", "C.fq"))
        self.assertEqual([r["input1"]["origin"] for r in receipts["samples"]], ["b", "c"])
        single, single_receipts = self.spec()
        self.assertEqual((single.extra_samples, set(single_receipts)), ((), {"input1", "input2"}))

    def test_invalid_batches_are_rejected_before_any_job(self):
        cases = [dict(samples=[{"input1": {"path": "b"}}]),
                 dict(samples=[{"input1": {"path": "b"}}], sample_labels=["only one"]),
                 dict(samples=[{"input1": {"path": "b"}}], sample_labels=["A", "bad\tlabel"]),
                 dict(samples=[], sample_labels=["A"]),
                 dict(sample_labels=["A"]),
                 dict(samples=[{"input1": {"path": "b"}, "input2": {"path": "c"}}], sample_labels=["A", "B"])]
        for extra in cases:
            with self.subTest(extra=extra), self.assertRaises(WorkerError):
                self.spec(**extra)


class BatchReceiptTests(unittest.TestCase):
    def test_client_checks_every_sample_receipt(self):
        from metapool.platform.wsl_client import WslClientError, WslJobController
        with tempfile.TemporaryDirectory() as folder:
            pins, receipts = [], []
            for name in ("a.fq", "b.fq"):
                path = Path(folder) / name
                path.write_text("@r\nACGT\n+\nIIII\n", encoding="utf-8")
                pin = {"path": "/mnt/x/" + name, "origin": str(path), "sha256": sha256_file(path),
                       "size_bytes": path.stat().st_size}
                pins.append(pin)
                receipts.append({"sha256": pin["sha256"], "size_bytes": pin["size_bytes"],
                                 "origin": pin["origin"], "source_path": pin["path"]})
            payload = {"input1": pins[0], "input2": None, "samples": [{"input1": pins[1], "input2": None}]}
            good = {"input1": receipts[0], "input2": None, "samples": [{"input1": receipts[1], "input2": None}]}
            WslJobController._check_input_receipts(payload, good)
            for bad in (dict(good, samples=[]),
                        dict(good, samples=[{"input1": dict(receipts[1], sha256="0" * 64), "input2": None}]),
                        {key: value for key, value in good.items() if key != "samples"}):
                with self.subTest(bad=bad), self.assertRaises(WslClientError):
                    WslJobController._check_input_receipts(payload, bad)


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.source = self.root / "reads;$().fna.gz"
        self.source.write_bytes(gzip.compress(b">same read\nATGATGATG\n", mtime=0))
        runtime = SimpleNamespace(root=self.root / "runtime", execution_context={"runtime_id": "r1"},
                                  registry=None)
        self.runtime, self.service = runtime, WorkerService(runtime)
        self.pin = {"path": "/mnt/c/reads;$().fna.gz", "origin": r"C:\reads;$().fna.gz",
                    "sha256": sha256_file(self.source), "size_bytes": self.source.stat().st_size}

    def tearDown(self):
        self.temp.cleanup()

    def test_raw_gzip_is_preserved_without_shell_and_receipt_is_reused(self):
        with patch("metapool.runtime.wsl_worker.validate_source_path", return_value=self.source), \
                patch("subprocess.Popen", side_effect=AssertionError("No process belongs in import")):
            first = self.service._import_input(self.pin)
            second = self.service._import_input(self.pin)
        self.assertEqual(first, second)
        native = Path(first["native_path"])
        self.assertEqual(native.suffix, ".gz")
        self.assertEqual(native.read_bytes(), self.source.read_bytes())
        self.assertEqual(first["sha256"], self.pin["sha256"])
        self.assertEqual(len(list((self.service.root / "imports").iterdir())), 1)

    def test_a_copy_another_window_made_in_this_time_is_taken(self):
        """Two windows begin analyses of the same reads together; the second one ended with «Directory not empty»."""
        from metapool.runtime import wsl_worker
        real, imports = wsl_worker.copy_pinned, self.service.root / "imports"
        for damaged in (False, True):
            theirs = []

            def copy(*args, **kwargs):
                if not theirs:
                    theirs.append(None)
                    theirs[0] = WorkerService(self.runtime)._import_input(self.pin)
                    if damaged:
                        Path(theirs[0]["native_path"]).write_bytes(b"modified")
                return real(*args, **kwargs)
            with self.subTest(damaged=damaged), patch.object(wsl_worker, "copy_pinned", copy), \
                    patch("metapool.runtime.wsl_worker.validate_source_path", return_value=self.source):
                if damaged:
                    with self.assertRaisesRegex(WorkerError, "imported input"):
                        self.service._import_input(self.pin)
                else:
                    self.assertEqual(self.service._import_input(self.pin), theirs[0])
            self.assertEqual([path.name for path in imports.iterdir()], [Path(theirs[0]["native_path"]).parent.name])
            shutil.rmtree(imports)

    def test_wrong_source_pin_never_publishes_import(self):
        bad = dict(self.pin, sha256="0" * 64)
        with patch("metapool.runtime.wsl_worker.validate_source_path", return_value=self.source):
            with self.assertRaisesRegex(WorkerError, "before import"):
                self.service._import_input(bad)
        self.assertEqual(list((self.service.root / "imports").iterdir()), [])

    def test_same_size_source_mutation_after_copy_is_rejected(self):
        calls = 0
        original = self.source.read_bytes()
        def hash_source(path):
            nonlocal calls
            if Path(path) == self.source:
                calls += 1
                if calls == 2:
                    self.source.write_bytes(bytes([original[0] ^ 1]) + original[1:])
            return sha256_file(path)
        with patch("metapool.runtime.wsl_worker.validate_source_path", return_value=self.source), \
                patch("metapool.runtime.wsl_worker.sha256_file", side_effect=hash_source):
            with self.assertRaisesRegex(WorkerError, "during import"):
                self.service._import_input(self.pin)
        self.assertEqual(list((self.service.root / "imports").iterdir()), [])

    def test_reuse_rejects_modified_native_data_or_receipt_location(self):
        with patch("metapool.runtime.wsl_worker.validate_source_path", return_value=self.source):
            receipt = self.service._import_input(self.pin)
            receipt_path = Path(receipt["native_path"]).parent / "receipt.json"
            changed = dict(receipt, native_path=str(self.source))
            atomic_json(receipt_path, changed)
            with self.assertRaisesRegex(WorkerError, "imported input"):
                self.service._import_input(self.pin)
            atomic_json(receipt_path, receipt)
            Path(receipt["native_path"]).write_bytes(b"modified")
            with self.assertRaisesRegex(WorkerError, "imported input"):
                self.service._import_input(self.pin)


class RuntimePinTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        self.source = self.runtime / "src" / "module.py"
        self.source.parent.mkdir()
        self.source.write_bytes(b"value = 1\n")
        package = self.root / "engines" / "test"
        package.mkdir(parents=True)
        (package / "kaiju").write_bytes(b"fake native identity")
        atomic_json(package / "engine.json", {"schema_version": 1, "engine_name": "kaiju",
            "build_id": "test", "upstream_version": "1.10.3",
            "upstream_commit": "a36cd21d1c04d17a4f7e3744c17e8e8508e69e3b",
            "build_kind": "upstream", "patchset": None, "platform": "linux",
            "adapter_protocol": "kaiju-dna-v1", "index_format": "test",
            "executables": {"kaiju": {"path": "kaiju", "sha256": sha256_file(package / "kaiju")}}})
        engine = EngineRegistry(self.root / "engines").pin("test")
        self.manifest = {"schema_version": 1, "protocol_version": 1, "runtime_id": "r1",
            "distribution": "TestDistro", "system": system_fingerprint(),
            "files_sha256": {"src/module.py": sha256_file(self.source)},
            "engines_root": str(self.root / "engines"),
            "engine_pins": {"test": {"manifest_sha256": engine.manifest_hash, "artifacts": dict(engine.hashes)}}}
        atomic_json(self.runtime / "worker-manifest.json", self.manifest)
        self.expected = sha256_file(self.runtime / "worker-manifest.json")

    def tearDown(self):
        self.temp.cleanup()

    def test_source_engine_and_manifest_changes_invalidate_pinned_runtime(self):
        pin = RuntimePin(self.runtime, self.expected)
        self.source.write_bytes(b"value = 2\n")
        with self.assertRaisesRegex(WorkerError, "source/fixture"):
            pin.verify()
        self.source.write_bytes(b"value = 1\n")
        (self.root / "engines/test/kaiju").write_bytes(b"replacement")
        with self.assertRaises(ValueError):
            pin.verify()
        with self.assertRaisesRegex(WorkerError, "Windows-selected"):
            RuntimePin(self.runtime, "0" * 64)

    def test_python_environment_change_blocks_new_operations(self):
        pin = RuntimePin(self.runtime, self.expected)
        with patch("metapool.runtime.wsl_worker.system_fingerprint", return_value={"changed": True}):
            with self.assertRaisesRegex(WorkerError, "environment"):
                pin.verify()

    def test_cancel_remains_available_when_runtime_is_invalid(self):
        runtime = SimpleNamespace(root=self.runtime, execution_context={}, registry=None,
                                  verify=lambda: (_ for _ in ()).throw(WorkerError("changed")))
        controller = SimpleNamespace(cancel_calls=0)
        def cancel():
            controller.cancel_calls += 1
        controller.cancel = cancel
        service = WorkerService(runtime, controller_factory=lambda *a, **k: controller)
        self.assertTrue(service.dispatch("cancel", {"run_id": "run1"})["accepted"])
        self.assertEqual(controller.cancel_calls, 1)
        with self.assertRaisesRegex(WorkerError, "changed"):
            service.dispatch("hello", {})


class ExecutionContextTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        package = self.root / "engines/kaiju/test"
        package.mkdir(parents=True)
        (package / "kaiju").write_bytes(b"fake")
        # not "1.10.3": its index is fake, and the catalogue refuses a Kaiju 1.10.3 database whose index format it
        # cannot read for the end-of-BWT window
        atomic_json(package / "engine.json", {"schema_version": 1, "engine_name": "kaiju",
            "build_id": "test", "upstream_version": "0-fixture",
            "upstream_commit": "a36cd21d1c04d17a4f7e3744c17e8e8508e69e3b", "build_kind": "upstream",
            "patchset": None, "platform": "linux", "adapter_protocol": "kaiju-dna-v1", "index_format": "fake",
            "executables": {"kaiju": {"path": "kaiju", "sha256": sha256_file(package / "kaiju")}}})
        self.database = self.root / "database"
        self.database.mkdir()
        (self.database / "nodes.dmp").write_text("1\t|\t1\t|\n", encoding="ascii")
        (self.database / "one.fmi").write_bytes(b"fake")
        atomic_json(self.database / "database.json", {"schema_version": 1, "db_id": "fake", "ready": True,
            "index_format": "fake", "taxonomy": {"path": "nodes.dmp", "sha256": sha256_file(self.database / "nodes.dmp")},
            "parts": [{"id": "one", "index": "one.fmi", "sha256": sha256_file(self.database / "one.fmi")}]})
        self.reads = self.root / "reads.fna"
        self.reads.write_text(">read\nATG\n", encoding="ascii")
        self.spec = JobSpec("test", self.database, self.reads)

    def tearDown(self):
        self.temp.cleanup()

    def test_context_snapshot_and_resume_identity_before_engine_launch(self):
        context = {"runtime_id": "r1", "pins": {"worker": "a"}}
        controller = JobController(self.root, execution_context=context)
        context["pins"]["worker"] = "changed caller data"
        run = controller.create(self.spec)
        self.assertEqual(controller.store.manifest(run)["execution_context"]["pins"]["worker"], "a")
        other = JobController(self.root, execution_context={"runtime_id": "r2"})
        with patch("subprocess.Popen", side_effect=AssertionError("No engine should launch")):
            with self.assertRaisesRegex(JobError, "execution context"):
                other.execute(run)

    def test_old_default_jobs_keep_absent_context_and_pinned_job_cannot_use_default(self):
        plain = JobController(self.root)
        old = plain.create(self.spec)
        self.assertNotIn("execution_context", plain.store.manifest(old))
        plain._restore(old)
        pinned = JobController(self.root, execution_context={"runtime_id": "r1"})
        new = pinned.create(self.spec)
        with self.assertRaisesRegex(JobError, "execution context"):
            plain._restore(new)
        with self.assertRaisesRegex(JobError, "execution context"):
            pinned._restore(old)

    def test_original_windows_provenance_is_frozen_inside_job_manifest(self):
        controller = JobController(self.root, execution_context={"runtime_id": "r1"})
        provenance = {"input1": {"origin": r"C:\chosen reads.fna", "sha256": sha256_file(self.reads),
                                 "native_path": str(self.reads)}}
        run = controller.create(self.spec, input_provenance=provenance)
        provenance["input1"]["origin"] = "later caller change"
        stored = controller.store.manifest(run)
        self.assertEqual(stored["input_provenance"]["input1"]["origin"], r"C:\chosen reads.fna")
        self.assertEqual(stored["inputs"]["input1"]["path"], str(self.reads.resolve()))
        controller._restore(run)

    def test_a_copy_changed_after_its_import_is_not_searched_under_that_receipt(self):
        controller = JobController(self.root, execution_context={"runtime_id": "r1"})
        receipt = {"input1": {"origin": r"C:\chosen reads.fna", "sha256": sha256_file(self.reads),
                              "size_bytes": self.reads.stat().st_size, "native_path": str(self.reads),
                              "path": str(self.reads)}}
        controller._restore(controller.create(self.spec, input_provenance=receipt))
        self.reads.write_text(self.reads.read_text(encoding="ascii").replace("A", "T"), encoding="ascii")
        with self.assertRaisesRegex(JobError, "changed before the job was created"):
            controller.create(self.spec, input_provenance=receipt)
        other = {"input1": dict(receipt["input1"], sha256=sha256_file(self.reads), path="/imports/elsewhere/input",
                                size_bytes=self.reads.stat().st_size)}
        with self.assertRaisesRegex(JobError, "changed before the job was created"):
            controller.create(self.spec, input_provenance=other)
        with self.assertRaisesRegex(JobError, "not of this job"):
            controller.create(self.spec, input_provenance={"samples": [{}]})
        kept = {"input1": dict(receipt["input1"], sha256=sha256_file(self.reads),
                               size_bytes=self.reads.stat().st_size)}
        controller._restore(controller.create(self.spec, input_provenance=kept))

    def test_owned_token_is_not_cleared_before_any_engine_launch(self):
        controller = JobController(self.root)
        run = controller.create(self.spec)
        original = controller._cancel
        stop = threading.Event()
        stop.set()
        with patch("subprocess.Popen", side_effect=AssertionError("No engine should launch")):
            with self.assertRaises(ProcessCancelled):
                controller.execute(run, cancel_event=stop)
        self.assertTrue(stop.is_set())
        self.assertIs(controller._cancel, original)
        self.assertIsNone(controller._active_run)
        # A stop received during restore also blocks engine inspection/launch.
        stop.clear()
        restore = controller._restore
        def stop_during_restore(run_id):
            result = restore(run_id)
            stop.set()
            return result
        with patch.object(controller, "_restore", side_effect=stop_during_restore), \
             patch("subprocess.Popen", side_effect=AssertionError("No engine should launch")):
            with self.assertRaises(ProcessCancelled):
                controller.execute(run, cancel_event=stop)
        self.assertEqual(controller.load(run)["state"], "cancelled")
        self.assertTrue(stop.is_set())
        self.assertIs(controller._cancel, original)

    def test_server_startup_stop_and_eof_reach_real_controller_without_monitor(self):
        real_thread = threading.Thread
        def without_monitor(*args, **kwargs):
            if kwargs.get("name") == "worker-cancel-monitor":
                return SimpleNamespace(start=lambda: None, join=lambda timeout: None)
            return real_thread(*args, **kwargs)
        controller = JobController(self.root)
        for disconnect in (False, True):
            with self.subTest(eof=disconnect):
                run = controller.create(self.spec)
                entered, release = threading.Event(), threading.Event()
                first = True
                def startup_gate():
                    nonlocal first
                    if first:
                        first = False
                        entered.set()
                        if not release.wait(timeout=36):
                            raise AssertionError("Startup gate timed out")
                runtime = SimpleNamespace(root=self.root, registry=controller.registry,
                    execution_context=None, data={}, verify=startup_gate)
                service = WorkerService(runtime, controller_factory=lambda *a, **k: controller)
                lines, output = queue.Queue(), io.BytesIO()
                server = WorkerServer(service,
                    SimpleNamespace(readline=lambda limit: lines.get(timeout=48)), output)
                with patch("metapool.runtime.wsl_worker.threading.Thread", side_effect=without_monitor), \
                     patch("subprocess.Popen", side_effect=AssertionError("No engine should launch")):
                    thread = real_thread(target=server.serve)
                    thread.start()
                    lines.put(frame("execute", {"run_id": run}, "fast-analysis"))
                    self.assertTrue(entered.wait(timeout=24))
                    if disconnect:
                        lines.put(b"")
                        self.assertTrue(server.disconnected.wait(timeout=24))
                    else:
                        lines.put(frame("cancel", {"run_id": run}, "stop"))
                        self.assertTrue(server.cancel_requested.wait(timeout=24))
                    release.set()
                    server._thread.join(timeout=36)
                    self.assertFalse(server._thread.is_alive())
                    if not disconnect:
                        lines.put(b"")
                    thread.join(timeout=48)
                    self.assertFalse(thread.is_alive())
                self.assertFalse((controller.store.paths(run)[0] / "results").exists())
                self.assertIsNone(controller._active_run)
                if not disconnect:
                    replies = {row["id"]: row for row in
                               [json.loads(line) for line in output.getvalue().splitlines()]
                               if row["type"] == "response"}
                    self.assertTrue(replies["stop"]["ok"])
                    self.assertFalse(replies["fast-analysis"]["ok"])
                    self.assertEqual(replies["fast-analysis"]["error"]["type"], "ProcessCancelled")
class ExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.run = self.root / "runtime" / "runs" / "run1"
        self.results = self.run / "results"
        self.results.mkdir(parents=True)
        atomic_json(self.run / "manifest.json", {"schema_version": 1, "run_id": "run1", "pinned": "fixture"})
        self.state = {"run_id": "run1", "state": "completed", "result_path": str(self.results / "classification.tsv"),
                      "can_resume": False, "manifest": {"large": "not a GUI response"}, "spec": {"mode": "monolithic"}}
        atomic_json(self.run / "state.json", self.state)
        from metapool.runtime.wsl_worker import REQUIRED_RESULTS
        files = {}
        for relative in REQUIRED_RESULTS:
            path = self.results / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(("fixture " + relative).encode("ascii"))
            files[relative] = {"path": str(path), "sha256": sha256_file(path), "size_bytes": path.stat().st_size}
        self.certificate = {"schema_version": 1, "manifest_sha256": sha256_file(self.run / "manifest.json"), "files": files}
        atomic_json(self.results / "completion.json", self.certificate)
        self.project = self.root / "windows-project"
        self.stage = self.project / "work" / "wsl-client" / "r1" / ".staging-test"
        self.stage.mkdir(parents=True)
        runtime = SimpleNamespace(root=self.root / "runtime", registry=None, execution_context={"runtime_id": "r1"},
                                  verify=lambda: None, data={"windows_project_mount": str(self.project), "runtime_id": "r1"})
        controller = SimpleNamespace(load=lambda run_id: dict(self.state), execute=lambda run_id: self.results / "classification.tsv",
                                     store=SimpleNamespace(paths=lambda run_id: (self.run, self.run / "work")))
        self.service = WorkerService(runtime, controller_factory=lambda *a, **k: controller)

    def tearDown(self):
        self.temp.cleanup()

    def test_export_contains_native_certificate_and_manifest_with_all_byte_pins(self):
        receipt = self.service.export_results("run1", str(self.stage))
        self.assertIn("manifest.json", receipt["inventory"])
        self.assertIn("results/completion.json", receipt["inventory"])
        self.assertNotIn("manifest", receipt["state"])
        for name, pin in receipt["inventory"].items():
            path = self.stage / name
            self.assertEqual(sha256_file(path), pin["sha256"])
            self.assertEqual(path.stat().st_size, pin["size_bytes"])
        copied = json.loads((self.stage / "results/completion.json").read_text())
        self.assertEqual(copied, self.certificate)
        self.assertEqual(receipt["receipt_sha256"], sha256_file(self.stage / "export-receipt.json"))
        self.assertEqual(receipt["classification_path"], str(self.results / "classification.tsv"))

    def test_compact_export_keeps_the_inventory_in_the_receipt_file_only(self):
        receipt = self.service.export_results("run1", str(self.stage), compact=True)
        stored = json.loads((self.stage / "export-receipt.json").read_text(encoding="utf-8"))
        self.assertNotIn("inventory", receipt)
        self.assertEqual(receipt["inventory_count"], len(stored["inventory"]))
        self.assertEqual(receipt["receipt_sha256"], sha256_file(self.stage / "export-receipt.json"))
        self.assertEqual({key: value for key, value in stored.items() if key != "inventory"},
                         {key: value for key, value in receipt.items() if key not in {"receipt_sha256", "inventory_count"}})

    def test_nonempty_or_external_export_destination_is_rejected(self):
        (self.stage / "existing").write_bytes(b"keep")
        with self.assertRaisesRegex(WorkerError, "empty client staging"):
            self.service.export_results("run1", str(self.stage))
        external = self.root / "external"
        external.mkdir()
        with self.assertRaisesRegex(WorkerError, "empty client staging"):
            self.service.export_results("run1", str(external))
        self.assertEqual((self.stage / "existing").read_bytes(), b"keep")

    def test_changed_result_or_wrong_manifest_cannot_publish_export_receipt(self):
        artifact = self.results / "classification.tsv"
        artifact.write_bytes(b"tampered")
        with self.assertRaisesRegex(WorkerError, "hash or location"):
            self.service.export_results("run1", str(self.stage))
        self.assertFalse((self.stage / "export-receipt.json").exists())
        self.certificate["manifest_sha256"] = "0" * 64
        atomic_json(self.results / "completion.json", self.certificate)
        with self.assertRaisesRegex(WorkerError, "completion certificate"):
            self.service.export_results("run1", str(self.stage))

    def test_certificate_cannot_add_an_outside_file(self):
        self.certificate["files"]["../outside"] = {"path": str(self.root / "outside"), "sha256": "0" * 64, "size_bytes": 0}
        atomic_json(self.results / "completion.json", self.certificate)
        with self.assertRaises(ValueError):
            self.service.export_results("run1", str(self.stage))
        self.assertFalse((self.stage / "export-receipt.json").exists())


class QueueInput:
    def __init__(self):
        self.lines = queue.Queue()
    def readline(self, limit):
        return self.lines.get(timeout=60)


class HistoryPaginationTests(unittest.TestCase):
    def setUp(self):
        self.records = [{"run_id": f"run{number:04d}", "state": "failed", "completed_parts": 0,
                         "total_parts": 3, "error": "Ошибка " * 900, "can_resume": True,
                         "spec": {"input1": "/root/runtime/imports/" + str(number)},
                         "manifest": {"large_pins": "not repeated in GUI history"}}
                        for number in range(30)]
        controller = SimpleNamespace(list_runs=lambda: list(self.records))
        runtime = SimpleNamespace(root=Path("."), registry=None, execution_context={}, verify=lambda: None)
        self.service = WorkerService(runtime, controller_factory=lambda *a, **k: controller)

    def test_history_larger_than_64k_is_delivered_exactly_across_bounded_pages(self):
        expected = [{key: value for key, value in record.items() if key != "manifest"}
                    for record in sorted(self.records, key=lambda row: row["run_id"], reverse=True)]
        # More than one bounded history page: it must arrive across pages.
        whole = json.dumps({"runs": expected}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.assertGreater(len(whole), MAX_HISTORY_BODY_BYTES)
        arguments, observed, pages = {"limit": 20}, [], 0
        while True:
            value = self.service.dispatch("list_runs", arguments)
            body = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self.assertLessEqual(len(body), MAX_HISTORY_BODY_BYTES)
            frame_bytes = encode_message({"protocol": 1, "id": "history", "type": "response", "ok": True,
                                          "result": value})
            self.assertLessEqual(len(frame_bytes), MAX_MESSAGE_BYTES)
            self.assertTrue(value["runs"])
            observed.extend(value["runs"])
            pages += 1
            self.assertLess(pages, 31)
            if value["next_cursor"] is None:
                break
            self.assertEqual(value["next_cursor"], value["runs"][-1]["run_id"])
            arguments = {"limit": 20, "cursor": value["next_cursor"]}
        self.assertGreater(pages, 1)
        self.assertEqual(observed, expected)

    def test_newer_jobs_between_pages_do_not_repeat_or_replace_old_identities(self):
        first = self.service.history({"limit": 2})
        self.assertEqual([row["run_id"] for row in first["runs"]], ["run0029", "run0028"])
        self.records.append(dict(self.records[0], run_id="run9999"))
        second = self.service.history({"limit": 2, "cursor": first["next_cursor"]})
        self.assertEqual([row["run_id"] for row in second["runs"]], ["run0027", "run0026"])
        self.assertEqual(self.service.history({"limit": 1})["runs"][0]["run_id"], "run9999")

    def test_invalid_cursor_limit_and_single_oversize_entry_fail_explicitly(self):
        for arguments in ({"cursor": "../run"}, {"cursor": "unknown"}, {"cursor": 1},
                          {"limit": True}, {"limit": 0}, {"limit": 21}, {"limit": "10"}, {"limit": 1.5}):
            with self.subTest(arguments=arguments), self.assertRaises(WorkerError):
                self.service.history(arguments)
        self.records = [{"run_id": "run0001", "error": "x" * MAX_MESSAGE_BYTES}]
        with self.assertRaisesRegex(WorkerError, "single history entry"):
            self.service.history({})

    def test_a_batch_of_many_samples_does_not_hide_the_other_analyses(self):
        """Its entry alone is longer than a page: it is a page of its own."""
        long = {"run_id": "run5000", "state": "completed", "sample_labels": [f"sample {number}" for number in range(5000)]}
        self.assertGreater(len(json.dumps(long)), MAX_HISTORY_BODY_BYTES)
        short = [{"run_id": f"run{number}", "state": "completed"} for number in (4000, 6000)]
        self.service.controller.list_runs = lambda: [long, *short]
        self.service._history_listing = None
        pages, arguments = [], {}
        while True:
            value = self.service.history(arguments)
            pages.append([run["run_id"] for run in value["runs"]])
            if value["next_cursor"] is None:
                break
            arguments = {"cursor": value["next_cursor"]}
        self.assertEqual(pages, [["run6000"], ["run5000"], ["run4000"]])

    def test_empty_history_and_cursor_at_oldest_return_empty_terminal_page(self):
        last = self.service.history({"cursor": "run0000"})
        self.assertEqual(last, {"runs": [], "next_cursor": None})
        self.records.clear()
        self.assertEqual(self.service.history({}), {"runs": [], "next_cursor": None})


class BlockingService:
    def __init__(self, *, startup_gate=False):
        self.started, self.finished, self.cancelled = threading.Event(), threading.Event(), threading.Event()
        self.release = threading.Event()
        if not startup_gate:
            self.release.set()
        self.controller = SimpleNamespace(cancel=self.cancel, on_progress=None)
    def cancel(self):
        self.cancelled.set()
    def dispatch(self, operation, arguments):
        if operation == "execute":
            self.started.set()
            self.release.wait(timeout=24)
            # Reproduce the controller's startup clear, including EOF racing
            # with startup. The server must reapply a pending cancellation.
            self.cancelled.clear()
            if self.controller.on_progress:
                self.controller.on_progress(ProgressEvent(RunState.RUNNING, 0, 3, "Started"))
            stopped = self.cancelled.wait(timeout=36)
            self.finished.set()
            if not stopped:
                raise AssertionError("Cancellation was lost")
            raise ProcessCancelled("Stopped")
        if operation == "cancel":
            self.cancel()
            return {"accepted": True}
        return {"hello": True}


class ServerLifecycleTests(unittest.TestCase):
    def start(self, service):
        self.input, self.output = QueueInput(), io.BytesIO()
        self.server = WorkerServer(service, self.input, self.output)
        self.thread = threading.Thread(target=self.server.serve)
        self.thread.start()
        self.input.lines.put(frame("execute", {"run_id": "run1"}, "exec1"))
        self.assertTrue(service.started.wait(timeout=24))

    def finish(self):
        self.input.lines.put(b"")
        self.thread.join(timeout=60)
        self.assertFalse(self.thread.is_alive())
        return [json.loads(line) for line in self.output.getvalue().splitlines()]

    def test_owned_cancel_is_accepted_during_execution_without_stopping_reader(self):
        service = BlockingService()
        self.start(service)
        self.input.lines.put(frame("cancel", {"run_id": "run1"}, "cancel1"))
        self.assertTrue(service.finished.wait(timeout=24))
        self.input.lines.put(frame("hello", {}, "hello2"))
        # FIFO EOF permits the writer to flush the final responses.
        rows = self.finish()
        replies = {row["id"]: row for row in rows if row["type"] == "response"}
        self.assertTrue(replies["cancel1"]["ok"])
        self.assertFalse(replies["exec1"]["ok"])
        self.assertEqual(replies["exec1"]["error"]["type"], "ProcessCancelled")
        self.assertTrue(replies["hello2"]["ok"])

    def test_a_long_create_is_stopped_by_its_task_and_frees_the_worker_at_once(self):
        # create, preflight and export run beside the reader, so Stop is read during
        # the copy; the reply comes when the worker is free again.
        class Creating:
            def __init__(self):
                self.controller = SimpleNamespace(cancel=lambda: None, on_progress=None)
                self.started = threading.Event()
                self.operation_cancel_event = None
            def dispatch(self, operation, arguments):
                if operation == "create":
                    self.started.set()
                    if not self.operation_cancel_event.wait(timeout=36):
                        raise AssertionError("Stop never reached the create request")
                    raise ProcessCancelled("Input preparation stopped; nothing was started")
                return {"operation": operation}
        service = Creating()
        self.input, self.output = QueueInput(), io.BytesIO()
        self.server = WorkerServer(service, self.input, self.output)
        self.thread = threading.Thread(target=self.server.serve)
        self.thread.start()
        self.input.lines.put(frame("create", {"spec": {}, "task_id": "t1"}, "create1"))
        self.assertTrue(service.started.wait(timeout=24))
        self.input.lines.put(frame("cancel", {"task_id": "t1"}, "cancel1"))
        for _ in range(6000):
            if b'"id":"create1"' in self.output.getvalue():
                break
            time.sleep(0.01)
        # The very next request after the reply is served, not refused as busy.
        self.input.lines.put(frame("status", {"run_id": "run1"}, "status1"))
        self.input.lines.put(frame("preflight", {"spec": {}}, "preflight1"))
        for _ in range(6000):  # a threaded reply: wait for it before EOF
            if b'"id":"preflight1"' in self.output.getvalue():
                break
            time.sleep(0.01)
        rows = self.finish()
        replies = {row["id"]: row for row in rows if row["type"] == "response"}
        self.assertTrue(replies["cancel1"]["ok"])
        self.assertEqual(replies["create1"]["error"]["type"], "ProcessCancelled")
        self.assertTrue(replies["status1"]["ok"])
        self.assertTrue(replies["preflight1"]["ok"], replies["preflight1"])

    def test_a_stop_that_outruns_its_request_refuses_it_before_anything_is_done(self):
        """Stop pressed in the moment between a long request's name and its arrival here."""
        class Nothing:
            def __init__(self):
                self.controller = SimpleNamespace(cancel=lambda: None, on_progress=None)
                self.asked = []
                self.operation_cancel_event = None
            def dispatch(self, operation, arguments):
                self.asked.append(operation)
                return {"operation": operation}
        service = Nothing()
        self.input, self.output = QueueInput(), io.BytesIO()
        self.server = WorkerServer(service, self.input, self.output)
        self.thread = threading.Thread(target=self.server.serve)
        self.thread.start()
        task = "9" * 32
        self.input.lines.put(frame("cancel", {"task_id": task}, "cancel1"))
        self.input.lines.put(frame("cleanup", {"runs": [], "task_id": task}, "cleanup1"))
        self.input.lines.put(frame("cleanup", {"runs": [], "task_id": "a" * 32}, "cleanup2"))
        for _ in range(6000):
            if b'"id":"cleanup2"' in self.output.getvalue():
                break
            time.sleep(0.01)
        replies = {row["id"]: row for row in self.finish() if row["type"] == "response"}
        self.assertFalse(replies["cancel1"]["ok"])          # it owns nothing yet, and the window reads no answer
        self.assertEqual(replies["cleanup1"]["error"]["type"], "ProcessCancelled")
        self.assertTrue(replies["cleanup2"]["ok"], replies["cleanup2"])   # another request of its own name runs
        self.assertEqual(service.asked, ["cleanup"])        # the stopped one never reached the deletions

    def test_wrong_run_cancel_does_not_interrupt_owned_execution_or_disconnect(self):
        service = BlockingService()
        self.start(service)
        self.input.lines.put(frame("cancel", {"run_id": "other"}, "badcancel"))
        self.input.lines.put(frame("cancel", {"run_id": "run1"}, "cancel1"))
        self.assertTrue(service.finished.wait(timeout=24))
        replies = {row["id"]: row for row in self.finish() if row["type"] == "response"}
        self.assertFalse(replies["badcancel"]["ok"])
        self.assertTrue(replies["cancel1"]["ok"])

    def test_eof_cancel_survives_controller_startup_clear(self):
        service = BlockingService(startup_gate=True)
        self.start(service)
        self.input.lines.put(b"")
        self.assertTrue(self.server.disconnected.wait(timeout=24))
        service.release.set()
        self.thread.join(timeout=60)
        self.assertFalse(self.thread.is_alive())
        self.assertTrue(service.finished.is_set())
        self.assertTrue(service.cancelled.is_set())

    def test_progress_backpressure_is_bounded(self):
        service = BlockingService()
        server = WorkerServer(service, io.BytesIO(), io.BytesIO())
        server._execute_id, server._run_id = "exec1", "run1"
        server._operation = "execute"
        for number in range(1000):
            server.progress(ProgressEvent(RunState.RUNNING, number, 1000, "Progress"))
        self.assertEqual(server.events.qsize(), 128)
        self.assertFalse(server.disconnected.is_set())


if __name__ == "__main__":
    unittest.main()
