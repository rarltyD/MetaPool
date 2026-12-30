"""WSL builder boundaries with fake indexing; native indexing is tested separately."""
import io
import json
from pathlib import Path
import queue
import shutil
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from metapool.database.catalog import DatabaseCatalog
from metapool.engines.kaiju.registry import sha256_file
from metapool.platform.process import ProcessCancelled
from metapool.runtime.store import atomic_json
from metapool.runtime.wsl_worker import (MAX_DATABASE_BODY_BYTES, MAX_HISTORY_BODY_BYTES, MAX_MESSAGE_BYTES, WorkerError,
    WorkerServer, WorkerService, encode_message, hash_pinned_file)


class BuildBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.sources = self.root / "sources"
        self.sources.mkdir()
        (self.sources / "proteins.faa").write_bytes(b">one_1\nACDEFGHIKLM\n>two_1\nNPQRSTVWYAC\n")
        (self.sources / "nodes.dmp").write_bytes(b"1\t|\t1\t|\n")
        (self.sources / "names.dmp").write_bytes(b"1\t|\troot\t|\t\t|\tscientific name\t|\n")
        (self.root / "runtime").mkdir()
        self.runtime = SimpleNamespace(root=self.root / "runtime", registry=None,
            execution_context={"backend": "wsl-linux-v1", "runtime_id": "r2", "fingerprint": "b" * 64},
            data={"engine_builds": {"upstream": "upstream"}}, verify=lambda: None)
        # not Kaiju 1.10.3: the catalogue refuses a 1.10.3 database whose index it cannot read
        self.engine = SimpleNamespace(platform="linux", build_kind="upstream", patchset=None, version="0-fake",
            build_id="upstream", manifest_hash="a" * 64, index_format="fake-fmi", require=lambda **kwargs: None)
        self.service = WorkerService(self.runtime)
        self.service.databases.engine_getter = lambda build_id: self.engine if build_id == "upstream" else None
        self.calls = []
        self.service.databases.builder = self.fake_builder
        self.pins = {}
        for role, name in (("prepared_fasta", "proteins.faa"), ("nodes", "nodes.dmp"), ("names", "names.dmp")):
            path = self.sources / name
            self.pins[role] = {"path": "/mnt/c/sources/" + name, "origin": "C:/sources/" + name,
                               "sha256": sha256_file(path), "size_bytes": path.stat().st_size}
        self.args = {"task_id": "build1", "db_id": "custom-two", "sources": self.pins,
                     "part_count": 2, "threads": 1, "memory_budget_mb": 256}
        self.mapping = {pin["path"]: self.sources / Path(pin["path"]).name for pin in self.pins.values()}
        self.mapper = patch("metapool.runtime.wsl_worker.validate_source_path", side_effect=lambda path: self.mapping[path])
        self.mapper.start()

    def tearDown(self):
        self.mapper.stop()
        self.temp.cleanup()

    def fake_builder(self, engine, proteins, nodes, destination, db_id, count, **kwargs):
        self.calls.append((engine, proteins, nodes, destination, db_id, count, kwargs))
        kwargs["on_progress"]("Building index part0001")
        if kwargs["cancel_event"].is_set():
            raise ProcessCancelled("Cancelled fake indexing")
        destination.mkdir(parents=True)
        shutil.copyfile(nodes, destination / "nodes.dmp")
        parts = []
        for number in range(1, count + 1):
            path = destination / f"part{number:04d}.fmi"
            path.write_bytes(f"fake-index-{number}".encode("ascii"))
            parts.append({"id": path.stem, "index": path.name, "sha256": sha256_file(path),
                          "record_count": 1, "protein_residues": 11})
        manifest = {"schema_version": 1, "ready": True, "db_id": db_id, "index_format": "fake-fmi",
                    "parts": parts, "record_count": count, "protein_residues": 11 * count,
                    "taxonomy": {"path": "nodes.dmp", "sha256": sha256_file(destination / "nodes.dmp")},
                    "builder": {"build_id": engine.build_id, "manifest_sha256": engine.manifest_hash},
                    "execution_context": kwargs["execution_context"],
                    "provenance": {"input_receipts": kwargs["source_provenance"], "source_sha256": sha256_file(proteins)}}
        if kwargs["names"]:
            shutil.copyfile(kwargs["names"], destination / "names.dmp")
            manifest["names"] = {"path": "names.dmp", "sha256": sha256_file(destination / "names.dmp")}
        atomic_json(destination / "database.json", manifest)
        kwargs["on_progress"]("Database ready; equivalence of a partitioned analysis is not certified")
        return destination

    def test_fixed_upstream_sources_and_context_are_pinned_before_ready_success(self):
        events = []
        self.service.on_database_progress = events.append
        result = self.service.dispatch("build_database", self.args)
        self.assertEqual(result["database_root"], str(self.runtime.root / "databases/custom-two"))
        self.assertEqual(result["task_id"], "build1")
        self.assertIs(self.calls[0][0], self.engine)
        self.assertEqual(events[-1]["completed_parts"], 2)
        description = json.loads((Path(result["database_root"]) / "database.json").read_text())
        self.assertEqual(description["provenance"]["input_receipts"], result["source_receipts"])
        self.assertEqual(description["execution_context"], self.runtime.execution_context)
        self.assertEqual(result["manifest_sha256"], sha256_file(Path(result["database_root"]) / "database.json"))
        for role, receipt in result["source_receipts"].items():
            self.assertEqual(receipt["origin"], self.pins[role]["origin"])
            self.assertEqual(sha256_file(receipt["native_path"]), self.pins[role]["sha256"])
        pin = DatabaseCatalog.pin(result["database_root"], self.engine)
        pin.parts[0].index.write_bytes(b"changed index")
        with self.assertRaises(ValueError):
            pin.verify(self.engine)

    def test_existing_database_is_preserved_before_any_import_or_builder_launch(self):
        destination = self.runtime.root / "databases/custom-two"
        destination.mkdir(parents=True)
        (destination / "user-file").write_bytes(b"preserve")
        with self.assertRaises(FileExistsError):
            self.service.dispatch("build_database", self.args)
        self.assertEqual(self.calls, [])
        self.assertFalse((self.runtime.root / "imports").exists())
        self.assertEqual((destination / "user-file").read_bytes(), b"preserve")

    def test_patched_or_foreign_builder_is_rejected_before_import(self):
        for field, value in (("platform", "windows"), ("build_kind", "mem_candidates"),
                             ("patchset", "required-observer.patch")):
            with self.subTest(field=field):
                original = getattr(self.engine, field)
                setattr(self.engine, field, value)
                try:
                    with self.assertRaisesRegex(WorkerError, "pinned native upstream"):
                        self.service.dispatch("build_database", self.args)
                finally:
                    setattr(self.engine, field, original)
        self.assertFalse((self.runtime.root / "imports").exists())
        self.assertEqual(self.calls, [])

    def test_source_mutation_during_cancellable_import_never_reaches_builder(self):
        source = self.sources / "proteins.faa"
        count = 0
        def change(path, check=None):
            nonlocal count
            if Path(path) == source:
                count += 1
                if count == 2:
                    source.write_bytes(source.read_bytes().replace(b"ACD", b"CAA", 1))
            return hash_pinned_file(Path(path), check)
        with patch("metapool.runtime.wsl_worker.hash_pinned_file", side_effect=change):
            with self.assertRaisesRegex(WorkerError, "during import"):
                self.service.dispatch("build_database", self.args)
        self.assertEqual(self.calls, [])
        self.assertFalse((self.runtime.root / "databases/custom-two").exists())
        self.assertEqual(list((self.runtime.root / "imports").iterdir()), [])

    def test_import_cancellation_preserves_no_partial_receipt_or_ready_database(self):
        source = self.sources / "proteins.faa"
        (self.sources / "proteins.faa").write_bytes(source.read_bytes() * 20000)
        self.pins["prepared_fasta"].update(sha256=sha256_file(source), size_bytes=source.stat().st_size)
        original = self.service.databases.check_cancelled
        checks = 0
        def cancel_during_copy():
            nonlocal checks
            checks += 1
            if checks == 8:
                self.service.databases.cancel()
            original()
        with patch.object(self.service.databases, "check_cancelled", side_effect=cancel_during_copy):
            with self.assertRaises(ProcessCancelled):
                self.service.dispatch("build_database", self.args)
        self.assertEqual(self.calls, [])
        self.assertFalse((self.runtime.root / "databases/custom-two").exists())
        self.assertEqual(list((self.runtime.root / "imports").iterdir()), [])

    def test_cancel_in_indexing_and_malformed_parameters_do_not_publish(self):
        def cancel_builder(*args, **kwargs):
            self.service.databases.cancel()
            self.service.databases.check_cancelled()
        self.service.databases.builder = cancel_builder
        with self.assertRaises(ProcessCancelled):
            self.service.dispatch("build_database", self.args)
        self.assertFalse((self.runtime.root / "databases/custom-two").exists())
        self.assertEqual(len(list((self.runtime.root / "imports").glob("*/receipt.json"))), 3)
        for changes in ({"part_count": True}, {"part_count": 0}, {"part_count": 257}, {"threads": 1 << 31},
                        {"memory_budget_mb": 127}, {"db_id": "../escape"}, {"executable": "unexpected"}):
            with self.subTest(changes=changes), self.assertRaises(WorkerError):
                self.service.dispatch("build_database", dict(self.args, **changes))

    def test_nullable_names_and_postpublication_cancel_keep_valid_package(self):
        self.args["sources"] = dict(self.pins, names=None)
        original = self.fake_builder
        def late_cancel(*args, **kwargs):
            result = original(*args, **kwargs)
            self.service.databases.cancel()
            return result
        self.service.databases.builder = late_cancel
        result = self.service.dispatch("build_database", self.args)
        self.assertIsNone(result["source_receipts"]["names"])
        self.assertTrue(Path(result["database_root"]).is_dir())

    def test_fast_startup_cancel_and_eof_block_publication_without_monitor(self):
        # Disable the old 20 ms reapplication mechanism: an accepted stop must
        # survive startup even if the complete tiny build would finish first.
        real_thread = threading.Thread
        def without_monitor(*args, **kwargs):
            if kwargs.get("name") == "worker-cancel-monitor":
                return SimpleNamespace(start=lambda: None, join=lambda timeout: None)
            return real_thread(*args, **kwargs)
        for disconnect in (False, True):
            with self.subTest(eof=disconnect):
                entered, release = threading.Event(), threading.Event()
                first = True
                def startup_gate():
                    nonlocal first
                    if first:
                        first = False
                        entered.set()
                        if not release.wait(timeout=36):
                            raise AssertionError("Startup gate timed out")
                self.runtime.verify = startup_gate
                lines, output = queue.Queue(), io.BytesIO()
                server = WorkerServer(self.service,
                    SimpleNamespace(readline=lambda limit: lines.get(timeout=48)), output)
                with patch("metapool.runtime.wsl_worker.threading.Thread", side_effect=without_monitor):
                    thread = real_thread(target=server.serve)
                    thread.start()
                    lines.put(encode_message({"protocol": 1, "id": "fast-build", "operation": "build_database",
                                              "arguments": self.args}))
                    self.assertTrue(entered.wait(timeout=24))
                    if disconnect:
                        lines.put(b"")
                        self.assertTrue(server.disconnected.wait(timeout=24))
                    else:
                        lines.put(encode_message({"protocol": 1, "id": "stop", "operation": "cancel",
                                                  "arguments": {"task_id": self.args["task_id"]}}))
                        self.assertTrue(server.cancel_requested.wait(timeout=24))
                    release.set()
                    server._thread.join(timeout=36)
                    self.assertFalse(server._thread.is_alive())
                    if not disconnect:
                        lines.put(b"")
                    thread.join(timeout=48)
                    self.assertFalse(thread.is_alive())
                self.assertEqual(self.calls, [])
                self.assertFalse((self.runtime.root / "imports").exists())
                self.assertFalse((self.runtime.root / "databases/custom-two").exists())
                if not disconnect:
                    replies = {row["id"]: row for row in
                               [json.loads(line) for line in output.getvalue().splitlines()]
                               if row["type"] == "response"}
                    self.assertTrue(replies["stop"]["ok"])
                    self.assertFalse(replies["fast-build"]["ok"])
                    self.assertEqual(replies["fast-build"]["error"]["type"], "ProcessCancelled")

    def ready_catalogue_package(self, directory_name, db_id):
        engine_root = self.root / "catalogue-engine"
        engine_root.mkdir(exist_ok=True)
        atomic_json(engine_root / "engine.json", {"build_id": self.engine.build_id})
        self.engine.root = engine_root
        self.runtime.data["engine_pins"] = {self.engine.build_id: {}}
        self.service._engine = lambda build_id: self.engine
        destination = self.runtime.root / "databases" / directory_name
        self.fake_builder(self.engine, self.sources / "proteins.faa", self.sources / "nodes.dmp",
            destination, db_id, 2, names=None, cancel_event=threading.Event(),
            on_progress=lambda message: None, source_provenance={},
            execution_context=self.runtime.execution_context)
        return destination

    def test_ready_staging_is_absent_from_every_page_until_atomic_publication(self):
        from metapool.core.files import publish_directory
        staging = self.ready_catalogue_package(".pending.building-1234", "pending")
        # Its ready manifest and all declared bytes are genuinely valid even
        # though publication has not occurred; pin validity alone is insufficient.
        self.assertEqual(DatabaseCatalog.pin(staging, self.engine).db_id, "pending")
        staging_manifest = (staging / "database.json").read_bytes()
        for name in ("_private", "not canonical", ".importing-1234"):
            shutil.copytree(staging, staging.parent / name)
        published = [self.ready_catalogue_package(name, name) for name in ("ready-a", "ready-b", "ready-c")]
        cursor, observed = None, []
        while True:
            page = self.service.catalog({"limit": 1, "cursor": cursor})
            observed.extend(page["databases"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
        self.assertEqual(observed, [str(path) for path in published])
        with self.assertRaisesRegex(WorkerError, "known database"):
            self.service.catalog({"cursor": "pending"})
        destination = staging.parent / "pending"
        publish_directory(staging, destination)
        result = self.service.catalog()["databases"]
        self.assertEqual(len(result), 4)
        self.assertIn(str(destination), result)
        self.assertEqual(result[str(destination)]["db_id"], "pending")
        self.assertEqual((destination / "database.json").read_bytes(), staging_manifest)

    def test_catalogue_rejects_published_id_mismatch_and_symlink_root(self):
        package = self.ready_catalogue_package("wrong-name", "actual-id")
        # A damaged package is hidden and named apart, never selectable.
        catalogue = self.service.catalog()
        self.assertEqual(catalogue["databases"], {})
        self.assertIn("directory does not match", catalogue["damaged"][0]["error"])
        package.rename(package.parent / "actual-id")
        package = package.parent / "actual-id"
        original = Path.is_symlink
        def package_symlink(path):
            return path == package or original(path)
        # Exercise the symlink boundary on Windows without requiring privileged
        # symlink creation. Genuine native symlinks require a separate Linux check.
        with patch.object(Path, "is_symlink", package_symlink), \
             patch("metapool.runtime.wsl_worker.DatabaseCatalog.pin", side_effect=AssertionError("Do not follow package link")):
            catalogue = self.service.catalog()
        self.assertEqual(catalogue["databases"], {})
        self.assertIn("symbolic link", catalogue["damaged"][0]["error"])


class FakeBuildService:
    def __init__(self):
        self.started, self.finished, self.cancelled, self.release = (threading.Event() for _ in range(4))
        self.controller = SimpleNamespace(on_progress=None, cancel=lambda: None)
        self.databases = SimpleNamespace(cancel=self.cancelled.set)
        self.on_database_progress = None
    def dispatch(self, operation, arguments):
        if operation == "build_database":
            self.started.set()
            self.release.wait(timeout=24)
            self.cancelled.clear()
            if self.on_database_progress:
                self.on_database_progress({"task_id": "build1", "message": "Indexing", "completed_parts": 0, "total_parts": 2})
            cancelled = self.cancelled.wait(timeout=36)
            self.finished.set()
            if not cancelled:
                raise AssertionError("Builder cancel was lost")
            raise ProcessCancelled("Build stopped")
        if operation == "cancel":
            self.cancelled.set()
            return {"task_id": arguments["task_id"], "accepted": True}
        return {}


class AsyncBuildTests(unittest.TestCase):
    def start(self):
        self.service = FakeBuildService()
        self.lines = queue.Queue()
        stream = SimpleNamespace(readline=lambda limit: self.lines.get(timeout=60))
        self.output = io.BytesIO()
        self.server = WorkerServer(self.service, stream, self.output)
        self.thread = threading.Thread(target=self.server.serve)
        self.thread.start()
        self.request("build_database", {"task_id": "build1"}, "builder")
        self.assertTrue(self.service.started.wait(timeout=24))
    def request(self, operation, arguments, request_id):
        self.lines.put(encode_message({"protocol": 1, "id": request_id, "operation": operation, "arguments": arguments}))
    def finish(self):
        self.lines.put(b"")
        self.thread.join(timeout=60)
        self.assertFalse(self.thread.is_alive())
        return [json.loads(line) for line in self.output.getvalue().splitlines()]
    def test_owned_build_cancel_progress_and_wrong_task_separation(self):
        self.start()
        self.service.release.set()
        self.request("cancel", {"run_id": "analysis"}, "wrongscope")
        self.request("cancel", {"task_id": "other"}, "wrongtask")
        self.request("execute", {"run_id": "analysis"}, "concurrent")
        self.request("cancel", {"task_id": "build1"}, "cancel")
        self.assertTrue(self.service.finished.wait(timeout=24))
        rows = self.finish()
        replies = {row["id"]: row for row in rows if row["type"] == "response"}
        for key in ("wrongscope", "wrongtask", "concurrent", "builder"):
            self.assertFalse(replies[key]["ok"])
        self.assertTrue(replies["cancel"]["ok"])
        progress = [row for row in rows if row["type"] == "progress"]
        self.assertEqual(progress[0]["scope"], "database")
        self.assertEqual(progress[0]["task_id"], "build1")
    def test_eof_build_cancel_survives_startup_clear(self):
        self.start()
        self.lines.put(b"")
        self.assertTrue(self.server.disconnected.wait(timeout=24))
        self.service.release.set()
        self.thread.join(timeout=60)
        self.assertFalse(self.thread.is_alive())
        self.assertTrue(self.service.finished.is_set())
        self.assertTrue(self.service.cancelled.is_set())


class CataloguePaginationTests(unittest.TestCase):
    def test_empty_catalogue_and_oversize_entry_are_explicitly_bounded(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine_root = root / "engine"
            engine_root.mkdir()
            atomic_json(engine_root / "engine.json", {"build_id": "upstream"})
            engine = SimpleNamespace(root=engine_root, manifest_hash="a" * 64)
            runtime = SimpleNamespace(root=root, registry=None, execution_context={},
                                      data={"engine_pins": {"upstream": {}}, "engine_builds": {"upstream": "upstream"}})
            service = WorkerService(runtime)
            service._engine = lambda build_id: engine
            self.assertEqual(service.catalog()["databases"], {})
            self.assertIsNone(service.catalog()["next_cursor"])
            with self.assertRaisesRegex(WorkerError, "known database"):
                service.catalog({"cursor": "removed"})
            database = root / "databases" / "oversize"
            database.mkdir(parents=True)
            atomic_json(database / "database.json", {"db_id": "oversize", "parts": [],
                "provenance": {"unbounded_user_metadata": "x" * (MAX_DATABASE_BODY_BYTES + 1)}})
            small, large = root / "databases" / "small", root / "databases" / "large"
            for folder, notes in ((small, "x"), (large, "x" * (MAX_HISTORY_BODY_BYTES * 3))):
                folder.mkdir()
                atomic_json(folder / "database.json", {"db_id": folder.name, "parts": [], "notes": notes})
            pins = {folder: SimpleNamespace(db_id=folder.name, manifest_sha256=sha256_file(folder / "database.json"))
                    for folder in (database, small, large)}
            # one over the page bound is a page of its own, one over its own bound is named; neither hides the rest
            with patch("metapool.runtime.wsl_worker.DatabaseCatalog.pin",
                       side_effect=lambda path, engine, *, contents=True: pins[Path(path)]):
                first = service.catalog()
                self.assertEqual([Path(path).name for path in first["databases"]], ["large"])
                self.assertEqual([entry["db_id"] for entry in first["damaged"]], ["oversize"])
                self.assertIn("too large to show", first["damaged"][0]["error"])
                second = service.catalog({"cursor": first["next_cursor"]})
                self.assertEqual(([Path(path).name for path in second["databases"]], second["next_cursor"]),
                                 (["small"], None))
            for folder in pins:
                shutil.rmtree(folder)
            atomic_json(engine_root / "engine.json", {"notes": "x" * MAX_MESSAGE_BYTES})
            with self.assertRaisesRegex(WorkerError, "Engine catalogue"):
                service.catalog()

    def test_compact_256_part_database_pages_preserve_full_native_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine_root = root / "engine"
            engine_root.mkdir()
            atomic_json(engine_root / "engine.json", {"build_id": "upstream", "runtime": "pinned"})
            engine = SimpleNamespace(root=engine_root, manifest_hash="a" * 64)
            runtime = SimpleNamespace(root=root, registry=None, execution_context={},
                                      data={"engine_pins": {"upstream": {}}, "engine_builds": {"upstream": "upstream"}})
            service = WorkerService(runtime)
            service._engine = lambda build_id: engine
            records = {}
            for number in range(4):
                database = root / "databases" / f"db{number}"
                database.mkdir(parents=True)
                data = {"db_id": f"db{number}", "ready": True, "execution_context": {"runtime_id": "r2"},
                        "provenance": {"input_receipts": {"prepared_fasta": {"origin": "C:/source.faa"}}},
                        "parts": [{"id": f"part{part:04d}", "record_count": 1, "protein_residues": 20,
                                   "sha256": "b" * 64, "index": "private/" + "x" * 100,
                                   "prepared": "prepared/source.faa", "prepared_sha256": "c" * 64}
                                  for part in range(256)]}
                atomic_json(database / "database.json", data)
                records[database] = SimpleNamespace(db_id=f"db{number}", manifest_sha256=sha256_file(database / "database.json"))
            before = {path: (path / "database.json").read_bytes() for path in records}
            cursor, observed = None, {}
            with patch("metapool.runtime.wsl_worker.DatabaseCatalog.pin", side_effect=lambda path, engine, *, contents=True: records[Path(path)] if contents is False else self.fail("listing read index contents")):
                while True:
                    response = service.catalog({"limit": 10, "cursor": cursor})
                    size = len(json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                    self.assertLessEqual(size, MAX_HISTORY_BODY_BYTES)
                    for native_path, data in response["databases"].items():
                        self.assertEqual(len(data["parts"]), 256)
                        self.assertEqual(set(data["parts"][0]), {"id", "record_count", "protein_residues", "sha256"})
                        self.assertIn("input_receipts", data["provenance"])
                        self.assertEqual(data["execution_context"]["runtime_id"], "r2")
                        self.assertNotIn(native_path, observed)
                        observed[native_path] = data
                    cursor = response["next_cursor"]
                    if cursor is None:
                        break
                self.assertEqual(len(observed), 4)
                with self.assertRaises(WorkerError):
                    service.catalog({"cursor": "unknown"})
                with self.assertRaises(WorkerError):
                    service.catalog({"limit": False})
            self.assertEqual(before, {path: (path / "database.json").read_bytes() for path in records})


if __name__ == "__main__":
    unittest.main()
