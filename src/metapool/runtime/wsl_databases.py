"""One cancellable native database build from explicitly pinned local sources.

The manager alone publishes a ready package. This boundary selects the pinned
upstream builder and records Windows source receipts before that publication.
"""
from pathlib import Path
import json
import re
import threading

from metapool.database.manager import build_database
from metapool.database.catalog import DatabaseCatalog
from metapool.engines.kaiju.registry import contained_path
from metapool.platform.process import ProcessCancelled


class WslDatabaseBuilder:
    def __init__(self, runtime, engine_getter, importer, *, builder=None):
        self.runtime, self.engine_getter, self.importer = runtime, engine_getter, importer
        self.builder = builder or build_database
        self.cancel_event = threading.Event()
        self._guard = threading.Lock()
        self.active_task = None

    def check_cancelled(self):
        if self.cancel_event.is_set():
            raise ProcessCancelled("Database building was cancelled; no ready package was published")

    def cancel(self):
        # Polling builder ProcessRunner owns the native process group. The
        # controller for an unrelated analysis is never signalled here.
        self.cancel_event.set()

    def build(self, arguments, on_progress=None, *, cancel_event=None):
        from .wsl_worker import WorkerError, _fields, _identifier, hash_pinned_file
        _fields(arguments, {"task_id", "db_id", "sources", "part_count", "threads", "memory_budget_mb"})
        task_id = _identifier(arguments["task_id"], "database task id")
        db_id = arguments["db_id"]
        if not isinstance(db_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", db_id):
            raise WorkerError("Database ID must contain letters, digits, dot, dash or underscore")
        part_count, threads, budget = arguments["part_count"], arguments["threads"], arguments["memory_budget_mb"]
        if type(part_count) is not int or not 1 <= part_count <= 256:
            raise WorkerError("Database part count must be an integer from 1 to 256")
        if type(threads) is not int or not 1 <= threads <= 0x7fffffff:
            raise WorkerError("Builder thread count must be a positive signed 32-bit integer")
        if type(budget) is not int or budget < 128:
            raise WorkerError("Builder memory budget must be an integer of at least 128 MiB")
        sources = arguments["sources"]
        _fields(sources, {"prepared_fasta", "nodes", "names"})
        if cancel_event is not None and not isinstance(cancel_event, threading.Event):
            raise TypeError("Owned build cancellation must be a threading.Event")
        with self._guard:
            if self.active_task is not None:
                raise WorkerError("This worker already owns a database build")
            self.active_task = task_id
            previous_cancel = self.cancel_event
            if cancel_event is None:
                self.cancel_event.clear()
            else:
                # The server reset this token before starting its thread. A
                # received stop/EOF must survive every later startup phase.
                self.cancel_event = cancel_event
        try:
            self.check_cancelled()
            self.runtime.verify()
            engine = self.engine_getter(self.runtime.data["engine_builds"]["upstream"])
            if engine.platform != "linux" or engine.build_kind != "upstream" or engine.patchset is not None:
                raise WorkerError("Database builder must be the explicitly pinned native upstream")
            destination = contained_path(self.runtime.root / "databases", db_id)
            if destination.exists() or destination.is_symlink():
                raise FileExistsError("Database ID already exists; choose a new version ID")
            completed = 0
            def emit(message):
                nonlocal completed
                # The manager's final notice follows atomic publication. A
                # late cancellation cannot revoke that valid ready package.
                if not message.startswith("Database ready;"):
                    self.check_cancelled()
                else:
                    completed = part_count
                match = re.fullmatch(r"Building index part([0-9]{4})", message)
                if match:
                    completed = max(completed, min(part_count, int(match[1]) - 1))
                if on_progress:
                    on_progress({"task_id": task_id, "message": message,
                                 "completed_parts": completed, "total_parts": part_count})
            emit('Checking and copying source proteins and taxonomy to Linux')
            receipts = {}
            for field in ("prepared_fasta", "nodes", "names"):
                self.check_cancelled()
                pin = sources[field]
                if field != "names" and pin is None:
                    raise WorkerError("Prepared protein FASTA and nodes.dmp are required")
                receipts[field] = self.importer(pin, check_cancelled=self.check_cancelled) if pin is not None else None
            self.runtime.verify()
            self.check_cancelled()
            context = self.runtime.execution_context
            # Packed proteins for MEM v2 and Greedy.
            result = self.builder(engine, receipts["prepared_fasta"]["native_path"],
                receipts["nodes"]["native_path"], destination, db_id, part_count,
                threads=threads, names=receipts["names"]["native_path"] if receipts["names"] else None,
                memory_budget_mb=budget, cancel_event=self.cancel_event, on_progress=emit,
                source_provenance=receipts, execution_context=context,
                protein_pack=True)
            # Never rewrite database.json after manager publication. The ready
            # manifest itself is pinned and inspected just like any analysis DB.
            if Path(result).resolve() != destination:
                raise WorkerError("Builder returned a package outside its owned destination")
            pin = DatabaseCatalog.pin(destination, engine)
            description = json.loads(pin.manifest.read_text(encoding="utf-8"))
            if (description.get("execution_context") != context or
                    description.get("provenance", {}).get("input_receipts") != receipts or
                    description.get("builder", {}).get("build_id") != engine.build_id or
                    description.get("builder", {}).get("manifest_sha256") != engine.manifest_hash):
                raise WorkerError("Ready database lost its pinned sources or builder execution context")
            self.runtime.verify()
            for receipt in receipts.values():
                if receipt is not None:
                    source = Path(receipt["native_path"])
                    if source.stat().st_size != receipt["size_bytes"] or hash_pinned_file(source) != receipt["sha256"]:
                        raise WorkerError("Pinned native database source changed during building")
            # A cancel after successful atomic publication is too late to undo
            # a valid package. Return success; the client can show it in catalog.
            completed = part_count
            if on_progress:
                on_progress({"task_id": task_id, "message": 'Database built and verified',
                             "completed_parts": completed, "total_parts": part_count})
            return {"task_id": task_id, "database_root": str(destination), "database_id": pin.db_id,
                    "source_receipts": receipts, "manifest_sha256": pin.manifest_sha256,
                    "execution_context": context}
        finally:
            with self._guard:
                self.active_task = None
                self.cancel_event = previous_cancel
