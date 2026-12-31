"""Control-channel failures and independent Windows result verification."""
import copy
import json
from pathlib import Path
import shutil
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)
from metapool.core.files import staging_directory
from metapool.core.models import KaijuProfile
from metapool.engines.kaiju.registry import sha256_file
from metapool.platform.process import ProcessCancelled
from metapool.platform.wsl_client import (COMMIT, REQUIRED_RESULTS, InputsChanged, JsonLineTransport,
                                        RequestHandle, WslClientError, WslJobController, verify_result_bundle)
from metapool.runtime import turns
from metapool.runtime.jobs import JobSpec


class WorkspaceTestDirectory:
    """Use an inherited ACL, like published workspace artifacts on Windows."""
    def __init__(self):
        self.parent = Path(__file__).resolve().parents[2] / "work/test-wsl-client"
        self.path = staging_directory(self.parent, "case-")
        self.name = str(self.path)

    def cleanup(self):
        resolved = self.path.resolve()
        if resolved.parent != self.parent.resolve() or not resolved.name.startswith("case-"):
            raise RuntimeError("Test cleanup escaped its workspace directory")
        shutil.rmtree(resolved)


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")


def bundle(root, *, run_id="tiny-job", runtime_id="tiny-runtime", fingerprint="1" * 64):
    native = "/root/metapool-wsl-runtime-v1/runs/" + run_id + "/results"
    manifest = {"run_id": run_id, "engine": {"upstream_commit": COMMIT},
                "execution_context": {"backend": "wsl-linux-v1", "runtime_id": runtime_id,
                                      "fingerprint": fingerprint, "worker_manifest_sha256": "2" * 64}}
    state = {"run_id": run_id, "state": "completed", "result_path": native + "/classification.tsv",
             "completed_parts": 3, "total_parts": 3, "can_resume": False}
    root.mkdir(parents=True, exist_ok=False)
    write_json(root / "manifest.json", manifest)
    write_json(root / "state.json", state)
    for name in REQUIRED_RESULTS:
        path = root / "results" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"test artifact\n")
    write_json(root / "results/summary.json", {"run_id": run_id, "objects": 1, "classified": 1})
    write_json(root / "results/report/summary.json", {
        "result_sha256": sha256_file(root / "results/classification.tsv"),
        "metadata_sha256": sha256_file(root / "results/reads.jsonl")})
    files = {name: {"path": native + "/" + name, "sha256": sha256_file(root / "results" / name),
                    "size_bytes": (root / "results" / name).stat().st_size} for name in REQUIRED_RESULTS}
    certificate = {"schema_version": 1, "manifest_sha256": sha256_file(root / "manifest.json"), "files": files}
    write_json(root / "results/completion.json", certificate)
    inventory = {path.relative_to(root).as_posix(): {"sha256": sha256_file(path), "size_bytes": path.stat().st_size}
                 for path in root.rglob("*") if path.is_file()}
    receipt = {"schema_version": 1, "run_id": run_id, "runtime_id": runtime_id, "inventory": inventory,
               "completion_sha256": inventory["results/completion.json"]["sha256"],
               "manifest_sha256": certificate["manifest_sha256"], "state": state,
               "classification_path": native + "/classification.tsv"}
    write_json(root / "export-receipt.json", receipt)
    receipt["receipt_sha256"] = sha256_file(root / "export-receipt.json")
    return receipt


class BundleTests(unittest.TestCase):
    def setUp(self):
        self.temp = WorkspaceTestDirectory()
        self.root = Path(self.temp.name) / "bundle"
        self.receipt = bundle(self.root)

    def tearDown(self):
        self.temp.cleanup()

    def verify(self, receipt=None):
        return verify_result_bundle(self.root, receipt or self.receipt, run_id="tiny-job", runtime_id="tiny-runtime",
                                    linux_root="/root/metapool-wsl-runtime-v1", runtime_fingerprint="1" * 64,
                                    worker_manifest_sha256="2" * 64)

    def test_native_certificate_and_byte_pins_accept_complete_bundle(self):
        self.assertEqual(self.verify()["native_state"]["state"], "completed")

    def test_changed_same_size_artifact_refused(self):
        path = self.root / "results/classification.tsv"
        path.write_bytes(b"TEST artifact\n")
        with self.assertRaisesRegex(WslClientError, "artifact changed"):
            self.verify()

    def test_missing_or_extra_files_never_published(self):
        (self.root / "extra.tmp").write_text("partial")
        with self.assertRaisesRegex(WslClientError, "coverage"):
            self.verify()

    def test_path_traversal_and_other_job_receipt_refused(self):
        receipt = copy.deepcopy(self.receipt)
        receipt["inventory"]["../escape"] = receipt["inventory"].pop("manifest.json")
        with self.assertRaises(WslClientError):
            self.verify(receipt)
        receipt = dict(self.receipt, run_id="another-job")
        with self.assertRaisesRegex(WslClientError, "another job"):
            self.verify(receipt)

    def test_fingerprint_cannot_be_replaced_by_ordinary_bundle(self):
        with self.assertRaisesRegex(WslClientError, "execution environment"):
            verify_result_bundle(self.root, self.receipt, run_id="tiny-job", runtime_id="tiny-runtime",
                                 linux_root="/root/metapool-wsl-runtime-v1", runtime_fingerprint="9" * 64)

    def compact(self, **changes):
        receipt = {key: value for key, value in self.receipt.items() if key != "inventory"}
        receipt["inventory_count"] = len(self.receipt["inventory"])
        return dict(receipt, **changes)

    def test_compact_receipt_takes_the_inventory_from_the_pinned_receipt_file(self):
        self.assertEqual(self.verify(self.compact())["native_state"]["state"], "completed")
        for name, changed in (("receipt hash", self.compact(receipt_sha256="0" * 64)),
                              ("completion", self.compact(completion_sha256="0" * 64)),
                              ("count", self.compact(inventory_count=1))):
            with self.subTest(changed=name):
                with self.assertRaises(WslClientError):
                    self.verify(changed)
        # The bytes of a listed file are still checked one by one.
        (self.root / "results/classification.tsv").write_bytes(b"TEST artifact\n")
        with self.assertRaisesRegex(WslClientError, "artifact changed"):
            self.verify(self.compact())

    def test_rpc_receipt_must_equal_exported_receipt(self):
        receipt = dict(self.receipt, completion_sha256="0" * 64)
        with self.assertRaisesRegex(WslClientError, "RPC receipt differs"):
            self.verify(receipt)


FAKE_WORKER = r'''
import json, sys
pending = None
for line in sys.stdin.buffer:
    request=json.loads(line)
    base={'protocol':1,'id':request['id'],'type':'response'}
    op=request['operation']
    if op=='execute':
        pending=request
        print(json.dumps({'protocol':1,'id':request['id'],'type':'progress','run_id':'tiny-job',
                          'state':'running','completed_parts':0,'total_parts':3,'message':'running'}),flush=True)
        continue
    if op=='build_database':
        pending=request
        print(json.dumps({'protocol':1,'id':request['id'],'type':'progress','scope':'database',
                          'task_id':request['arguments']['task_id'],'completed_parts':0,
                          'total_parts':3,'message':'building'}),flush=True)
        continue
    if op=='cancel':
        target = {'task_id':pending['arguments']['task_id']} if pending['operation']=='build_database' else {'run_id':'tiny-job'}
        print(json.dumps(dict(base,ok=True,result=dict(target,accepted=True))),flush=True)
        print(json.dumps({'protocol':1,'id':pending['id'],'type':'response','ok':False,
                          'error':{'type':'ProcessCancelled','message':'native cancelled'}}),flush=True)
        pending=None
        continue
    if op=='oversize':
        print('x'*(1024*1024+1),flush=True)
        continue
    if op=='invalid_result':
        print(json.dumps(dict(base,ok=True,result=[])),flush=True)
        continue
    if op=='disconnect':
        break
    if op=='crash':
        sys.exit(3)
    print(json.dumps(dict(base,ok=True,result={'operation':op})),flush=True)
'''


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = WorkspaceTestDirectory()
        self.script = Path(self.temp.name) / "fake-worker.py"
        self.script.write_text(FAKE_WORKER, encoding="utf-8")
        self.transport = None

    def tearDown(self):
        if self.transport is not None:
            try:
                self.transport.close(timeout=60)
            except WslClientError:
                pass
        self.temp.cleanup()

    def start(self, callback=None):
        self.transport = JsonLineTransport([sys.executable, str(self.script)], on_progress=callback)
        return self.transport

    def test_cancel_response_received_while_execute_is_waiting(self):
        progress = threading.Event()
        transport = self.start(lambda message: progress.set())
        execution = transport.request("execute", {"run_id": "tiny-job"}, wait=False)
        self.assertTrue(progress.wait(60))
        cancel = transport.request("cancel", {"run_id": "tiny-job"}, wait=False)
        self.assertTrue(cancel.wait(60)["accepted"])
        with self.assertRaises(ProcessCancelled):
            execution.wait(60)

    def test_slow_progress_callback_does_not_block_cancel_reader(self):
        blocked, release = threading.Event(), threading.Event()
        def slow(message):
            blocked.set()
            release.wait(60)
        transport = self.start(slow)
        execution = transport.request("execute", {"run_id": "tiny-job"}, wait=False)
        self.assertTrue(blocked.wait(60))
        self.assertTrue(transport.request("cancel", {"run_id": "tiny-job"}, timeout=24)["accepted"])
        release.set()
        with self.assertRaises(ProcessCancelled):
            execution.wait(60)

    def test_malformed_response_and_oversized_frame_fail_without_hanging(self):
        for operation in ("invalid_result", "oversize"):
            with self.subTest(operation=operation):
                transport = self.start()
                with self.assertRaises(WslClientError):
                    transport.request(operation, timeout=60)
                transport.close(timeout=60)

    def test_eof_cannot_be_a_successful_response(self):
        with self.assertRaisesRegex(WslClientError, "disconnected"):
            self.start().request("disconnect", timeout=60)

    def test_a_dead_worker_can_be_closed_every_time(self):
        # a non-zero exit code raised on every close would keep the window from
        # reconnecting and from closing after the worker died.
        transport = self.start()
        with self.assertRaisesRegex(WslClientError, "disconnected"):
            transport.request("crash", timeout=60)
        transport.process.wait(60)
        first = transport.close(timeout=60)
        self.assertEqual((first["exit_code"], first["shutdown_method"]), (3, "already exited"))
        self.assertEqual(transport.close(timeout=60), first)

    def test_database_progress_and_cancel_share_task_identity(self):
        progress = threading.Event()
        messages = []
        def receive(message):
            messages.append(message)
            progress.set()
        transport = self.start(receive)
        build = transport.request("build_database", {"task_id": "db-task"}, wait=False)
        self.assertTrue(progress.wait(60))
        self.assertEqual(messages[0]["scope"], "database")
        self.assertEqual(messages[0]["task_id"], "db-task")
        self.assertEqual(transport.request("cancel", {"task_id": "db-task"}, timeout=24),
                         {"task_id": "db-task", "accepted": True})
        with self.assertRaises(ProcessCancelled):
            build.wait(60)


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.temp = WorkspaceTestDirectory()
        self.project = Path(self.temp.name)
        self.source = self.project / "reads with spaces.fna"
        self.source.write_text(">r\nACGT\n", encoding="ascii")
        self.receipt = bundle(self.project / "native-bundle")
        self.config = {"schema_version": 1, "distribution": "Explicit distro", "user": "root",
                       "linux_root": "/root/metapool-wsl-runtime-v1", "python": "/usr/bin/python3",
                       "worker_module": "metapool.runtime.wsl_worker", "runtime_id": "tiny-runtime",
                       "runtime_fingerprint": "1" * 64, "worker_manifest_sha256": "2" * 64}
        write_json(self.project / "wsl-worker.json", self.config)
        self.mappings = {}
        self.calls = []
        self.corrupt = False
        self.bad_hello = False
        self.capabilities = []
        self.found = None
        self.drive = None
        self.created = []
        outer = self
        class FakeTransport:
            error = None
            stderr_tail = b""
            def __init__(self, argv, **kwargs):
                outer.argv = argv
            def close(self, **kwargs):
                return {"worker_exit_confirmed": True}
            def request(self, operation, arguments=None, **kwargs):
                outer.calls.append(operation)
                if operation == "hello":
                    return {"protocol_version": 1, "runtime_id": "other" if outer.bad_hello else "tiny-runtime",
                            "fingerprint": "1" * 64, "upstream_commit": COMMIT, "worker_manifest_sha256": "2" * 64,
                            "distribution": "Explicit distro", "user": 0, "linux_root": "/root/metapool-wsl-runtime-v1",
                            **({"capabilities": list(outer.capabilities)} if outer.capabilities else {})}
                if operation == "find_created":
                    if outer.found is None:
                        return {"run_id": None}
                    return {"run_id": outer.found, "state": dict(outer.receipt["state"], run_id=outer.found,
                                                                 state="prepared", result_path=None)}
                if operation == "linux_drive":
                    return {"drive": outer.drive}
                if operation == "catalog":
                    return {"engines": {"native-engine": {}}, "databases": {"/root/metapool-wsl-runtime-v1/databases/tiny": {"db_id": "tiny"}}}
                if operation in {"preflight", "create"}:
                    if operation == "create":
                        outer.created.append(copy.deepcopy(arguments))
                    pins = arguments["spec"]
                    first = dict(pins["input1"], source_path=pins["input1"]["path"], native_path="/root/import/input")
                    return {"run_id": "tiny-job", "state": dict(outer.receipt["state"], state="prepared", result_path=None),
                            "input_receipts": {"input1": first, "input2": None}}
                if operation in {"execute", "status"}:
                    value = {"run_id": "tiny-job", "state": copy.deepcopy(outer.receipt["state"])}
                    return SimpleNamespace(wait=lambda: value) if kwargs.get("wait") is False else value
                if operation == "export_results":
                    destination = outer.mappings[arguments["destination"]]
                    shutil.copytree(outer.project / "native-bundle", destination, dirs_exist_ok=True)
                    if outer.corrupt:
                        (destination / "results/classification.tsv").write_bytes(b"TEST artifact\n")
                    return copy.deepcopy(outer.receipt)
                if operation == "list_runs":
                    return {"runs": [copy.deepcopy(outer.receipt["state"])], "next_cursor": None}
                raise AssertionError(operation)
        self.factory = FakeTransport

    def tearDown(self):
        self.temp.cleanup()

    def mapper(self, path):
        value = "/mnt/c/test/" + str(len(self.mappings))
        self.mappings[value] = path
        return value

    def controller(self):
        controller = WslJobController(self.project, transport_factory=self.factory, path_mapper=self.mapper)
        with patch("metapool.platform.wsl_client.shutil.which", return_value="wsl.exe"):
            controller.connect()
            controller.catalog()
        return controller

    def spec(self):
        return JobSpec("native-engine", "/root/metapool-wsl-runtime-v1/databases/tiny", self.source,
                       profile=KaijuProfile(mode="mem"), mode="mem_replay")

    def test_wrong_runtime_never_reaches_catalog_or_mutating_operations(self):
        self.bad_hello = True
        with self.assertRaisesRegex(WslClientError, "identity differs"):
            self.controller()
        self.assertEqual(self.calls, ["hello"])

    def test_native_inputs_and_verified_cache_keep_linux_provenance(self):
        controller = self.controller()
        run_id = controller.create(self.spec())
        result = controller.execute(run_id)
        self.assertTrue(result.is_file())
        self.assertEqual(controller.load(run_id)["result_path"], str(result))
        self.assertIn("/root/", controller.load(run_id)["native_result_path"])
        view = controller.result_view(result)
        self.assertTrue(Path(view["objects_tsv"]).is_file())
        native_receipt = json.loads((result.parents[1] / "export-receipt.json").read_text())
        self.assertEqual(native_receipt["classification_path"], self.receipt["classification_path"])
        calls = len(self.calls)
        controller.list_runs()
        controller.load(run_id)
        controller.result_view(result)
        self.assertEqual(len(self.calls), calls, "GUI cached reads must not perform RPC")
        exports = self.calls.count("export_results")
        self.assertEqual(controller.execute(run_id), result)
        self.assertEqual(self.calls.count("export_results"), exports)

    def test_a_turn_asks_for_its_job_before_reading_its_inputs_again(self):
        # a create asked again with the same key answers the job it made, even if a
        # file changed since; a new job pins exactly the bytes counted when the turns were planned
        controller = self.controller()
        with self.assertRaisesRegex(WslClientError, "cannot run an analysis in turns"):
            controller.find_created("k" * 32)
        self.capabilities = ["analysis_turns_v1"]
        controller = self.controller()
        self.found = "tiny-job"
        mapped = len(self.mappings)
        self.assertEqual(controller.find_created("k" * 32), "tiny-job")
        self.assertEqual(controller.create(self.spec(), request_key="k" * 32, expected_inputs=[["0" * 64, None]]),
                         "tiny-job")
        self.assertEqual((self.created, len(self.mappings)), ([], mapped))   # nothing read, nothing created
        self.found = None
        counted = sha256_file(self.source)
        for expected in ([["0" * 64, None]], [["0" * 64]], [[counted, counted]], [[]], [[counted, None], [counted, None]], []):
            with self.subTest(expected=expected), self.assertRaises(InputsChanged) as changed:
                controller.create(self.spec(), request_key="k" * 32, expected_inputs=expected)
            self.assertEqual(changed.exception.samples, [0])
            self.assertEqual(self.created, [])
        # single reads: the count of the turns names one file (runtime/turns.count_sample), a record of the queue may say None too
        for expected in ([[counted, None]], [turns.count_sample(self.source)["sha256"]], [None]):
            with self.subTest(expected=expected):
                self.assertEqual(controller.create(self.spec(), request_key="k" * 32, expected_inputs=expected,
                                                   output_drive="G:"), "tiny-job")
                self.assertEqual((self.created[0]["request_key"], self.created[0]["output_drive"]), ("k" * 32, "G:"))
                self.created.clear()
        controller.create(self.spec(), request_key="k" * 32, output_drive="G:")
        # an ordinary job sends neither
        controller.create(self.spec(), output_drive="G:")
        self.assertNotIn("request_key", self.created[1])
        self.assertNotIn("output_drive", self.created[1])

    def test_a_plan_says_whether_the_windows_copy_stays_only_to_a_runtime_that_reads_it(self):
        # a window that keeps each turn only in the chosen folder deletes its own copy; an
        # older runtime is not sent the field it would refuse, and its plan keeps every copy
        sent, answers = [], []
        parent = self.factory

        class Planning(parent):
            def request(inner, operation, arguments=None, **kwargs):
                if operation != "plan_turns":
                    return parent.request(inner, operation, arguments, **kwargs)
                sent.append(copy.deepcopy(arguments))
                plan = {"samples": [{"objects": 1}], "turns": [[0]], "unfit": [], "rooms": {"planned": 1, "strict": 1},
                        "needs": [{"planned": 1, "strict": 1}], "unfit_needs": [], "drive": "G:", "copies": 2}
                plan.update(answers.pop(0) if answers else {})
                return plan

        self.factory = Planning
        self.capabilities = ["analysis_turns_v1"]
        older = self.controller()
        self.assertEqual(older.plan_turns(self.spec(), output_drive="G:", window_copy="deleted")["stays"], 2)
        self.assertNotIn("window_copy", sent[-1])
        self.capabilities = ["analysis_turns_v1", "analysis_turns_v2"]
        newer = self.controller()
        answers.append({"stays": 1})
        self.assertEqual(newer.plan_turns(self.spec(), output_drive="G:", window_copy="deleted")["stays"], 1)
        self.assertEqual(sent[-1]["window_copy"], "deleted")
        newer.plan_turns(self.spec(), output_drive="G:")
        self.assertNotIn("window_copy", sent[-1])                    # kept: what build 8 sent
        with self.assertRaisesRegex(ValueError, "kept or deleted"):
            newer.plan_turns(self.spec(), window_copy="moved")
        answers.append({"stays": "1"})
        with self.assertRaisesRegex(WslClientError, "Malformed plan"):
            newer.plan_turns(self.spec(), window_copy="deleted")

    def test_the_drive_of_the_linux_disk_is_asked_and_checked(self):
        self.capabilities = ["analysis_turns_v1"]
        controller = self.controller()
        for drive in ("G:", None):
            self.drive = drive
            self.assertEqual(controller.linux_drive(), drive)
        for drive in ("g:", "G:\\", "/mnt/g", 7):
            self.drive = drive
            with self.subTest(drive=drive), self.assertRaisesRegex(WslClientError, "Malformed drive"):
                controller.linux_drive()

    def test_changed_input_during_mapping_refused_before_create(self):
        controller = self.controller()
        def mutate(path):
            path.write_bytes(path.read_bytes() + b"N")
            return "/mnt/c/input"
        controller.path_mapper = mutate
        with self.assertRaisesRegex(WslClientError, "input changed"):
            controller.create(self.spec())
        self.assertNotIn("create", self.calls)

    def test_bad_transfer_cannot_publish_or_mark_client_completed(self):
        controller = self.controller()
        self.corrupt = True
        controller.create(self.spec())
        with self.assertRaisesRegex(WslClientError, "artifact changed"):
            controller.execute("tiny-job")
        self.assertFalse((controller.cache_root / "tiny-job").exists())
        self.assertEqual(controller.load("tiny-job")["state"], "failed")
        self.assertIsNone(controller.load("tiny-job")["result_path"])

    def test_history_pages_are_fetched_in_background_then_cached(self):
        parent = self.factory
        pages = []
        state = self.receipt["state"]
        class Paginated(parent):
            def request(inner, operation, arguments=None, **kwargs):
                if operation == "list_runs":
                    pages.append(dict(arguments))
                    if arguments.get("cursor") is None:
                        return {"runs": [dict(state, run_id="tiny-z")], "next_cursor": "tiny-z"}
                    return {"runs": [dict(state, run_id="tiny-a")], "next_cursor": None}
                return super().request(operation, arguments, **kwargs)
        self.factory = Paginated
        controller = self.controller()
        self.assertEqual([row["run_id"] for row in controller.refresh_runs()], ["tiny-z", "tiny-a"])
        self.assertEqual(pages, [{"limit": 10}, {"limit": 10, "cursor": "tiny-z"}])
        controller.list_runs()
        controller.load("tiny-a")
        self.assertEqual(len(pages), 2, "Cached history access must not fetch another page")

    def test_repeated_job_across_history_pages_is_refused(self):
        parent = self.factory
        state = self.receipt["state"]
        class Repeated(parent):
            def request(inner, operation, arguments=None, **kwargs):
                if operation == "list_runs":
                    return {"runs": [dict(state, run_id="tiny-z")], "next_cursor": "tiny-z"}
                return super().request(operation, arguments, **kwargs)
        self.factory = Repeated
        controller = self.controller()
        with self.assertRaisesRegex(WslClientError, "repeats a job"):
            controller.refresh_runs()
        self.assertEqual(controller.list_runs(), [])

    def test_analysis_owner_stop_before_entry_is_not_cleared(self):
        controller = self.controller()
        stop = threading.Event()
        stop.set()
        with self.assertRaises(ProcessCancelled):
            controller.execute("tiny-job", cancel_event=stop)
        self.assertNotIn("execute", self.calls)
        self.assertTrue(stop.is_set())
        self.assertIsNone(controller._active_run)
        self.assertTrue(controller._execute_guard.acquire(blocking=False))
        controller._execute_guard.release()

    def test_analysis_owner_stop_during_connect_precedes_execute_request(self):
        controller = self.controller()
        stop = threading.Event()
        connect = controller.connect
        def connect_then_stop():
            result = connect()
            stop.set()
            return result
        with patch.object(controller, "connect", side_effect=connect_then_stop):
            with self.assertRaises(ProcessCancelled):
                controller.execute("tiny-job", cancel_event=stop)
        self.assertNotIn("execute", self.calls)
        self.assertTrue(stop.is_set())

    def test_analysis_stop_during_enqueue_is_repeated_for_owned_run(self):
        stop, received = threading.Event(), threading.Event()
        parent, targets = self.factory, []
        class StopAtEnqueue(parent):
            def request(inner, operation, arguments=None, **kwargs):
                if operation == "cancel":
                    targets.append(dict(arguments))
                    received.set()
                    return SimpleNamespace(wait=lambda: {"run_id": "tiny-job", "accepted": True})
                if operation == "execute":
                    self.calls.append(operation)
                    self.assertIs(kwargs.get("wait"), False)
                    stop.set()
                    def wait():
                        self.assertTrue(received.wait(24))
                        raise ProcessCancelled("Native owned run stopped")
                    return SimpleNamespace(wait=wait)
                return super().request(operation, arguments, **kwargs)
        self.factory = StopAtEnqueue
        controller = self.controller()
        with self.assertRaises(ProcessCancelled):
            controller.execute("tiny-job", cancel_event=stop)
        self.assertEqual(targets, [{"run_id": "tiny-job"}])
        self.assertTrue(stop.is_set())
        self.assertIsNone(controller._active_run)

    def test_analysis_owner_event_alone_relays_stop_while_native_request_waits(self):
        stop, received = threading.Event(), threading.Event()
        parent, targets = self.factory, []
        class StopWhileWaiting(parent):
            def request(inner, operation, arguments=None, **kwargs):
                if operation == "cancel":
                    targets.append(dict(arguments))
                    received.set()
                    return SimpleNamespace(wait=lambda: {"run_id": "tiny-job", "accepted": True})
                if operation == "execute":
                    self.calls.append(operation)
                    def wait():
                        stop.set()
                        self.assertTrue(received.wait(24), "The owner event must be relayed without a GUI cancel call")
                        raise ProcessCancelled("Native owned run stopped")
                    return SimpleNamespace(wait=wait)
                return super().request(operation, arguments, **kwargs)
        self.factory = StopWhileWaiting
        controller = self.controller()
        with self.assertRaises(ProcessCancelled):
            controller.execute("tiny-job", cancel_event=stop)
        self.assertEqual(targets, [{"run_id": "tiny-job"}])
        self.assertTrue(stop.is_set())
        self.assertIsNone(controller._active_run)

    def test_invalid_analysis_owner_token_precedes_transport_access(self):
        controller = self.controller()
        with self.assertRaisesRegex(TypeError, "threading.Event"):
            controller.execute("tiny-job", cancel_event=True)
        self.assertNotIn("execute", self.calls)


class BuilderTests(unittest.TestCase):
    """Database success requires source receipts and the published native identity."""
    mapper = ControllerTests.mapper
    controller = ControllerTests.controller
    tearDown = ControllerTests.tearDown

    def setUp(self):
        ControllerTests.setUp(self)
        self.proteins, self.nodes, self.names = [self.project / name for name in ("proteins.faa", "nodes.dmp", "names.dmp")]
        self.proteins.write_bytes(b">p_1\nMPEPTIDE\n")
        self.nodes.write_bytes(b"taxonomy fixture\n")
        self.names.write_bytes(b"names fixture\n")
        self.capability = True
        self.published = {}
        self.bad_builder = False
        self.bad_receipt = False
        self.mutate_source = False
        self.cancel_build = False
        self.cancel_after_publication = False
        self.build_arguments = None
        self.cancel_arguments = None
        outer, parent = self, self.factory
        class BuilderTransport(parent):
            def __init__(inner, argv, **kwargs):
                super().__init__(argv, **kwargs)
                inner.progress = kwargs["on_progress"]
            def request(inner, operation, arguments=None, **kwargs):
                if operation == "hello":
                    result = super().request(operation, arguments, **kwargs)
                    if outer.capability:
                        result.update(capabilities=["build_database_v1", "catalog_pagination_v1"],
                                      database_builder_build_id="native-builder")
                    return result
                if operation == "catalog":
                    result = super().request(operation, arguments, **kwargs)
                    result["engines"]["native-builder"] = {"build_kind": "upstream", "upstream_commit": COMMIT,
                                                            "manifest_sha256": "3" * 64}
                    result["databases"].update(copy.deepcopy(outer.published))
                    result["next_cursor"] = None
                    return result
                if operation == "cancel":
                    outer.cancel_arguments = arguments
                    handle = RequestHandle("cancel", "cancel", arguments["task_id"])
                    handle.result = dict(arguments, accepted=True)
                    handle.ready.set()
                    return handle
                if operation == "build_database":
                    outer.calls.append(operation)
                    outer.build_arguments = copy.deepcopy(arguments)
                    inner.progress({"scope": "database", "task_id": arguments["task_id"], "completed_parts": 1,
                                    "total_parts": arguments["part_count"], "message": "one part ready"})
                    if outer.cancel_build:
                        raise ProcessCancelled("Database building was cancelled")
                    sources = arguments["sources"]
                    receipts = {key: (dict(pin, source_path=pin["path"],
                                           native_path="/root/metapool-wsl-runtime-v1/imports/" + key)
                                      if pin is not None else None) for key, pin in sources.items()}
                    if outer.bad_receipt:
                        receipts["prepared_fasta"]["sha256"] = "0" * 64
                    root = "/root/metapool-wsl-runtime-v1/databases/" + arguments["db_id"]
                    context = {"backend": "wsl-linux-v1", "runtime_id": "tiny-runtime", "fingerprint": "1" * 64,
                               "worker_manifest_sha256": "2" * 64}
                    manifest = {"db_id": arguments["db_id"], "ready": True, "manifest_sha256": "4" * 64,
                                "parts": [{"id": str(index)} for index in range(arguments["part_count"])],
                                "provenance": {"input_receipts": receipts, "source_sha256": sources["prepared_fasta"]["sha256"]},
                                "taxonomy": {"sha256": sources["nodes"]["sha256"]}, "execution_context": context,
                                "builder": {"build_id": "other-builder" if outer.bad_builder else "native-builder",
                                            "manifest_sha256": "3" * 64}}
                    if sources["names"] is not None:
                        manifest["names"] = {"sha256": sources["names"]["sha256"]}
                    outer.published[root] = manifest
                    if outer.cancel_after_publication:
                        inner.progress({"scope": "database", "task_id": arguments["task_id"],
                                        "completed_parts": arguments["part_count"],
                                        "total_parts": arguments["part_count"], "message": "ready published"})
                    if outer.mutate_source:
                        outer.proteins.write_bytes(outer.proteins.read_bytes() + b"A")
                    value = {"task_id": arguments["task_id"], "database_root": root,
                             "database_id": arguments["db_id"], "source_receipts": receipts,
                             "manifest_sha256": "4" * 64, "execution_context": context}
                    handle = RequestHandle("build", "build_database", arguments["task_id"])
                    handle.result = value
                    handle.ready.set()
                    return handle if kwargs.get("wait") is False else value
                return super().request(operation, arguments, **kwargs)
        self.factory = BuilderTransport

    def build(self, controller, names=None, **kwargs):
        return controller.build_database(self.proteins, self.nodes, "custom-v1", 3, names=names, **kwargs)

    def test_legacy_runtime_gate_precedes_source_reads_or_build_request(self):
        self.capability = False
        controller = self.controller()
        self.assertFalse(controller.supports_database_build)
        with self.assertRaisesRegex(WslClientError, "does not provide build_database_v1"):
            controller.build_database(self.project / "missing.faa", self.nodes, "custom-v1", 3)
        self.assertNotIn("build_database", self.calls)

    def test_selected_sources_ready_catalogue_and_context_are_required(self):
        controller = self.controller()
        progress = []
        controller.on_package_progress = progress.append
        result = self.build(controller, self.names, threads=2)
        self.assertEqual(result, "/root/metapool-wsl-runtime-v1/databases/custom-v1")
        self.assertEqual(controller.build_record()["state"], "completed")
        self.assertEqual(controller.build_record()["database_root"], result)
        self.assertEqual(self.build_arguments["threads"], 2)
        self.assertEqual(self.build_arguments["sources"]["prepared_fasta"]["sha256"], sha256_file(self.proteins))
        self.assertEqual(progress[0]["scope"], "database")
        self.assertEqual(progress[0]["completed_parts"], 1)
        calls = len(self.calls)
        controller.build_record()
        self.assertEqual(len(self.calls), calls, "GUI build state must be cached")

    def test_optional_names_remain_absent(self):
        controller = self.controller()
        result = self.build(controller)
        self.assertIsNone(self.build_arguments["sources"]["names"])
        self.assertNotIn("names", controller.catalog_cache["databases"][result])

    def test_changed_windows_source_cannot_be_successful_build(self):
        controller = self.controller()
        self.mutate_source = True
        with self.assertRaisesRegex(WslClientError, "Original selected input changed"):
            self.build(controller)
        self.assertEqual(controller.build_record()["state"], "failed")
        self.assertIsNone(controller.build_record()["database_root"])

    def test_wrong_receipt_or_builder_version_is_refused(self):
        for field in ("bad_receipt", "bad_builder"):
            with self.subTest(field=field):
                self.bad_receipt = self.bad_builder = False
                setattr(self, field, True)
                controller = self.controller()
                with self.assertRaises(WslClientError):
                    self.build(controller)
                self.assertEqual(controller.build_record()["state"], "failed")

    def test_task_cancel_is_nonblocking_and_distinct_from_analysis_cancel(self):
        controller = self.controller()
        self.cancel_build = True
        controller.on_package_progress = lambda message: controller.cancel()
        with self.assertRaises(ProcessCancelled):
            self.build(controller)
        self.assertEqual(self.cancel_arguments, {"task_id": self.build_arguments["task_id"]})
        self.assertEqual(controller.build_record()["state"], "cancelled")
        self.assertFalse(self.published)

    def test_late_cancel_cannot_revoke_a_verified_ready_publication(self):
        controller = self.controller()
        self.cancel_after_publication = True
        def late_cancel(message):
            if message["completed_parts"] == message["total_parts"]:
                controller.cancel()
        controller.on_package_progress = late_cancel
        result = self.build(controller)
        self.assertEqual(controller.build_record()["state"], "completed")
        self.assertTrue(controller.build_record()["cancel_too_late"])
        self.assertEqual(controller.build_record()["database_root"], result)
        self.assertTrue(controller.catalog_cache["databases"][result]["ready"])

    def test_invalid_part_count_is_refused_before_native_mutation(self):
        controller = self.controller()
        for value in (0, 257, True):
            with self.subTest(value=value), self.assertRaises(WslClientError):
                controller.build_database(self.proteins, self.nodes, "custom-v1", value)
        self.assertNotIn("build_database", self.calls)

    def test_gui_stop_before_method_entry_survives_startup_reset(self):
        controller = self.controller()
        stop = threading.Event()
        stop.set()
        with self.assertRaises(ProcessCancelled):
            self.build(controller, cancel_event=stop)
        self.assertNotIn("build_database", self.calls)
        self.assertEqual(controller.build_record()["state"], "cancelled")

    def test_stop_during_connect_is_not_cleared(self):
        controller = self.controller()
        original = controller.connect
        def cancel_connect():
            controller.cancel()
            return original()
        controller.connect = cancel_connect
        with self.assertRaises(ProcessCancelled):
            self.build(controller)
        self.assertNotIn("build_database", self.calls)

    def test_stop_during_enqueue_is_repeated_after_build_request(self):
        controller = self.controller()
        original = controller._transport.request
        order = []
        def request(operation, arguments=None, **kwargs):
            if operation == "build_database":
                controller.cancel()
            order.append(operation)
            return original(operation, arguments, **kwargs)
        controller._transport.request = request
        self.build(controller)
        self.assertEqual([item for item in order if item in {"cancel", "build_database"}],
                         ["cancel", "build_database", "cancel"])
        self.assertTrue(controller.build_record()["cancel_too_late"])

    def test_catalogue_pages_preserve_all_part_ids_and_engine_pins(self):
        parent = self.factory
        pages = []
        class Paginated(parent):
            def request(inner, operation, arguments=None, **kwargs):
                if operation != "catalog":
                    return super().request(operation, arguments, **kwargs)
                result = super().request(operation, arguments, **kwargs)
                pages.append(dict(arguments))
                db_id = "db-b" if arguments.get("cursor") else "db-a"
                result["databases"] = {"/root/metapool-wsl-runtime-v1/databases/" + db_id:
                                       {"db_id": db_id, "parts": [{"id": str(i)} for i in range(256)]}}
                result["next_cursor"] = None if arguments.get("cursor") else db_id
                return result
        self.factory = Paginated
        controller = self.controller()
        self.assertEqual(pages, [{"limit": 10}, {"limit": 10, "cursor": "db-a"}])
        self.assertEqual(len(controller.catalog_cache["databases"]), 2)
        for database in controller.catalog_cache["databases"].values():
            self.assertEqual([part["id"] for part in database["parts"]], [str(i) for i in range(256)])

    def test_engine_change_between_catalogue_pages_is_refused(self):
        parent = self.factory
        class ChangedEngine(parent):
            def request(inner, operation, arguments=None, **kwargs):
                result = super().request(operation, arguments, **kwargs)
                if operation == "catalog":
                    result["databases"] = {"/root/metapool-wsl-runtime-v1/databases/db-a": {"db_id": "db-a"}}
                    result["next_cursor"] = "db-a"
                    if arguments.get("cursor"):
                        result["engines"]["native-builder"]["manifest_sha256"] = "9" * 64
                return result
        self.factory = ChangedEngine
        with self.assertRaisesRegex(WslClientError, "engine catalogue changed"):
            self.controller()


if __name__ == "__main__":
    unittest.main()
