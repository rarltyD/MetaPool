"""Jobs over every part of a database: monolithic, MEM v2 and Greedy over all parts.

Checkpoints certify complete local outputs, not algorithmic equivalence. A
cancelled process's partial output is never a checkpoint or a final result.
"""

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
import ctypes
import copy
import errno
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import threading
import time
from typing import Callable

from metapool.core.models import KaijuProfile, RunState
from metapool import kaiju_pins
from metapool.core.files import publish_directory, replace_with_retry
from metapool.database.catalog import DatabaseCatalog, DatabasePin
from metapool.engines.kaiju.adapter import (SESSION_READY_LINES, KaijuAdapter, greedy_frontier_patchset,
                                            index_in_place, mem_patchset)
from metapool.engines.kaiju.output import parse_results
from metapool.engines.kaiju.registry import EnginePin, EngineRegistry, contained_path, parallel_files, sha256_file
from metapool.gui.contracts import ProgressEvent
from metapool.platform.disk import (FLOOR as DISK_FLOOR, UNKNOWN_DRIVE_MESSAGE, DiskGuard, Room, gib,
                                    low_space_message, room, windows_drive_unknown)
from metapool.platform.process import ProcessCancelled, ProcessRunner, stop_left_behind
from metapool.results.reducer import reduce_outputs
from .input import InputFormatError, canonicalize_samples
from .store import JobError, RunStore, atomic_json, fsync_paths, utc_now

MAX_BATCH_SAMPLES = 64

# what the user is told when the Linux file system has gone read-only. The
# kernel remounts an ext4 volume that way the moment it finds damage, so this is
# never something MetaPool can put right: it says what happened and stops.
READ_ONLY_MESSAGE = (
    "MetaPool's Linux file system has become read-only, so nothing can be written and the analysis "
    "cannot run. Linux does this to a disk it has found damage on, to keep it from getting worse. "
    "Close MetaPool and repair the disk as docs/read_only_disk.md describes; databases and finished "
    "analyses are not changed by this.")
# a job that would start below the disk floor (platform/disk.py) is refused.
START_SPACE_MESSAGE = ("Starting this analysis needs {need} GiB of free disk and only {free} GiB can be "
                       "written{where}. Free space, then start or resume the analysis.")
START_MINIMUM = 64 * 1024 * 1024
START_FACTOR = 3


def start_reserve(input_bytes: int) -> int:
    """The startup reserve of a job, beside the floor: its inputs are copied into Linux and
    read into canonical FASTA. It is checked before the inputs are copied and again when the job
    is created; the plan of an analysis in turns uses the same rule (runtime/turns.py)."""
    return max(START_MINIMUM, input_bytes * START_FACTOR)


def low_space_error(space: Room) -> JobError:
    """The refusal below the disk floor. `low_space` marks it, so that a Greedy-by-levels
    group it stopped is planned smaller: a JobError the groups do not recognise would bring
    the same group back on resume."""
    error = JobError(low_space_message(space))
    error.low_space = space
    return error


def _room_now(path) -> Room:
    """What can be written now, for a message; a disk that cannot even be asked is full."""
    try:
        return room(path)
    except OSError:
        return Room(0, 0)


def sample_inputs(spec: "JobSpec") -> list[tuple[str, str | None]]:
    return [(str(spec.input1), None if spec.input2 is None else str(spec.input2)), *spec.extra_samples]


def sample_labels(spec: "JobSpec") -> list[str]:
    return list(spec.sample_labels) or [Path(first).name for first, _ in sample_inputs(spec)]


# «experimental_parts» (a plain merge of per-part answers, known to differ from single-database
# Kaiju) is no mode any more; results of such old jobs still open (results/report.py).
MODES = ("monolithic", "mem_replay", "greedy_replay")


@dataclass(frozen=True)
class JobSpec:
    engine_build_id: str
    database_root: str | Path
    input1: str | Path
    input2: str | Path | None = None
    profile: KaijuProfile = field(default_factory=KaijuProfile)
    memory_budget_mb: int = 4096
    mode: str = "monolithic"
    # A batch: further samples as (R1, R2-or-None), searched together with the
    # first one in a single pass over every database part (like kaiju-multi).
    extra_samples: tuple = ()
    sample_labels: tuple = ()

    def __post_init__(self):
        samples = tuple((str(first), None if second is None else str(second)) for first, second in self.extra_samples)
        object.__setattr__(self, "extra_samples", samples)
        object.__setattr__(self, "sample_labels", tuple(str(label) for label in self.sample_labels))
        if len(samples) + 1 > MAX_BATCH_SAMPLES:
            raise ValueError(f"A batch holds at most {MAX_BATCH_SAMPLES} samples")
        if any((second is None) != (self.input2 is None) for _, second in samples):
            raise ValueError("All samples of a batch must be single-end, or all paired-end")
        if self.sample_labels and len(self.sample_labels) != len(samples) + 1:
            raise ValueError("Sample labels must name every sample of the batch")
        if self.mode not in MODES:
            raise ValueError("Job mode must be monolithic, mem_replay or greedy_replay")
        if (isinstance(self.memory_budget_mb, bool)
                or not isinstance(self.memory_budget_mb, int) or self.memory_budget_mb < 128):
            raise ValueError("Memory budget must be an integer of at least 128 MiB")
        if not isinstance(self.profile, KaijuProfile):
            raise TypeError("Job profile must be KaijuProfile")
        if self.mode == "mem_replay" and self.profile.mode != "mem":
            raise ValueError("Global MEM replay requires the MEM search profile")
        if self.mode == "greedy_replay" and self.profile.mode != "greedy":
            raise ValueError("Global Greedy replay requires the Greedy search profile")


def available_memory_mb() -> float | None:
    if os.name == "nt":
        class Status(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        status = Status()
        status.dwLength = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.ullAvailPhys / (1024 * 1024)
    else:
        try:
            for line in Path("/proc/meminfo").read_text().splitlines():
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024
        except (OSError, ValueError):
            pass
    return None


class _LoggedRunner(ProcessRunner):
    def __init__(self, store: RunStore, run_id: str, *, at_once: int = 1, **kwargs):
        """at_once: as many processes of this job run programs at the same time, each with a runner of its own and its
        share of the limit (runtime/helpers.py). None of them sees the others' programs, so the job's peak is
        journalled as this one's so many times: never less than it was."""
        super().__init__(**kwargs)
        self.store, self.run_id, self.at_once = store, run_id, at_once

    def _job_peak_mb(self) -> float | None:
        return None if self.peak_total_mb is None else self.peak_total_mb * self.at_once

    def run(self, argv, **kwargs):
        started, error, wall = time.monotonic(), None, time.time()
        try:
            return super().run(argv, **kwargs)
        except Exception as caught:
            error = f"{type(caught).__name__}: {caught}"
            raise
        finally:
            self.store.append_command(self.run_id, {
                "argv": argv, "cwd": str(kwargs["cwd"]),
                "stdout": str(kwargs["stdout"]), "stderr": str(kwargs["stderr"]),
                "started_unix": round(wall, 3),  # parallel parts overlap in time
                "elapsed_seconds": time.monotonic() - started,
                "sampled_engine_peak_rss_mb": self.last_peak_rss_mb,
                "sampled_job_peak_mb": self._job_peak_mb(),  # all engines together so far
                "termination": self.last_termination,
                "error": error})

    def record_session(self, record):
        # One journal line per long-lived frontier session (all its requests).
        self.store.append_command(self.run_id, dict(record, sampled_job_peak_mb=self._job_peak_mb()))


class JobController:
    def __init__(self, project_root: str | Path,
                 on_progress: Callable[[ProgressEvent], None] | None = None,
                 *, adapter_factory=KaijuAdapter, execution_context: dict | None = None):
        self.project_root = Path(project_root).resolve()
        self.store = RunStore(self.project_root)
        self.registry = EngineRegistry(self.project_root / "engines" / "kaiju")
        self.on_progress = on_progress
        self.adapter_factory = adapter_factory
        if execution_context is not None:
            if not isinstance(execution_context, dict):
                raise TypeError("Execution context must be a JSON object")
            # Freeze a JSON snapshot, rather than sharing caller-owned mutable
            # configuration with an already prepared or running analysis.
            execution_context = json.loads(json.dumps(execution_context, allow_nan=False))
        self.execution_context = execution_context
        # Optional pinned helper/Krona packages (results.kaiju_outputs); a
        # worker without them publishes exactly the previous result layout.
        self.postprocess = None
        # Pinned MEM v2 coordinator package (mpmem); without it MEM over parts is refused.
        self.mem_v2 = None
        # Pinned native Greedy coordinator package (mpgreedy); None keeps the Python coordinator.
        self.greedy_native = None
        # where the window copies a finished job's results (a /mnt/<letter> folder; set by
        # wsl_worker.register_export_cache). Greedy by levels keeps room for that copy when it
        # lands on the drive that holds the Linux disk. None: no window copies this job.
        self.delivery = None
        self._cancel = threading.Event()
        self._disk_guard = None
        self._guard = threading.Lock()
        self._active_run = None
        self._runner = None

    def load(self, run_id: str) -> dict:
        return self.store.load(run_id)

    def list_runs(self) -> list[dict]:
        return self.store.list_runs()

    def _pin(self, spec: JobSpec, *, contents: bool = True, check=None) -> tuple[EnginePin, DatabasePin, int | None]:
        """contents=False skips hashing the parts: preflight and create check the
        RAM limit first and hash afterwards."""
        engine = self.registry.pin(spec.engine_build_id)
        database = DatabaseCatalog.pin(spec.database_root, engine, contents=contents, check=check)
        if spec.mode == "monolithic" and len(database.parts) != 1:
            raise JobError("Monolithic analysis requires a package with one complete index")
        if spec.mode == "mem_replay":
            # MEM over parts is MEM v2 only (lengths + listing, mpmem)
            engine.require(index_format=database.index_format, required_patchset=mem_patchset(engine))
            if engine.upstream_commit != kaiju_pins.COMMIT or database.index_format != kaiju_pins.INDEX_FORMAT:
                raise JobError(f"MEM replay requires the audited Kaiju {kaiju_pins.VERSION} commit and index format")
        if spec.mode == "greedy_replay":
            engine.require(index_format=database.index_format,
                           required_patchset=greedy_frontier_patchset(engine))
            if (engine.build_kind != "patched"
                    or engine.upstream_commit != kaiju_pins.COMMIT
                    or database.index_format != kaiju_pins.INDEX_FORMAT):
                raise JobError(f"Greedy replay requires the audited patched Kaiju {kaiju_pins.VERSION} build")
            self._replay_sources(database)
        # no mode needs a global database length: each asks every part and merges the answers itself
        global_length = None
        for pair in sample_inputs(spec):
            for path in pair:
                if path is not None and not Path(path).is_file():
                    raise FileNotFoundError(path)
        return engine, database, global_length

    @staticmethod
    def _replay_sources(database: DatabasePin) -> tuple[dict[str, Path], Path] | None:
        """Prepared part FASTA files and the ordinal ledger of an older package;
        None for a package that carries packed proteins (see _protein_reference)."""
        description = json.loads(database.manifest.read_text(encoding="utf-8"))
        if (description.get("provenance", {}).get("index_record_order") != "prepared-file-order"
                or description.get("builder", {}).get("upstream_commit")
                != kaiju_pins.COMMIT):
            raise JobError("MEM replay needs a package with the audited builder and original record order")
        if database.protein_pack is not None:
            return None
        if len(database.replay_sources) != len(database.parts) + 1:
            raise JobError("MEM replay needs every prepared protein part and its ordinal ledger; install a replay demo or build a new package")
        root = database.manifest.parent
        return ({part["id"]: contained_path(root, part["prepared"])
                 for part in description["parts"]},
                contained_path(root, description["record_ledger"]["path"]))

    def _check_native_residues(self, spec: JobSpec, database: DatabasePin, mem_v2: bool, adapter) -> None:
        """13-bit packed proteins need mpmem-v3 / mpgreedy-v3: refused before
        the inputs are prepared and the pack (hundreds of GB) is hashed."""
        if getattr(database, "protein_pack", None) is None or not (mem_v2 or spec.mode == "greedy_replay"):
            return
        from metapool.results.greedy_native import native_supported
        from metapool.results.packed_reference import native_reads, pack_encoding
        package = self.mem_v2 if mem_v2 else getattr(self, "greedy_native", None)
        if not mem_v2 and (package is None or not native_supported(adapter)):
            return  # Greedy runs in the Python coordinator (greedy_jobs.run_chunks), which reads every encoding
        encoding = pack_encoding(database.protein_pack)
        if not native_reads(encoding, package):
            tool = "MEM v2 coordinator (mpmem)" if mem_v2 else "native Greedy coordinator (mpgreedy)"
            raise JobError("This database keeps its proteins three per 13 bits; the "
                           f"pinned {tool} cannot read them: update MetaPool")

    def _protein_reference(self, database: DatabasePin):
        """Packed proteins read by MEM v2 and Greedy: the database's own pack, or
        one cache per exact part FASTA + ledger set of an older package (shared
        by both modes; "_" keeps the folder outside the analysis ID namespace)."""
        from metapool.results.packed_reference import (cached_packed_reference, database_packed_reference,
                                                        taxonomy_kaiju_reads)
        taxonomy_kaiju_reads(database.taxonomy, self._check_cancelled)
        sources = self._replay_sources(database)
        if sources is None:
            reference = database_packed_reference(database.protein_pack, database.replay_sources[0][1],
                                                  tuple(part.part_id for part in database.parts),
                                                  check_cancelled=self._check_cancelled)
        else:
            part_fastas, ledger = sources
            reference = cached_packed_reference(part_fastas, ledger, database.taxonomy,
                                                self.store.work_root / "_greedy-references",
                                                check_cancelled=self._check_cancelled)
        # the packed proteins and the indexes are of one build: the merging tools take the pack's counts, and
        # an index of another build would give occurrences of records the pack does not hold where it holds them
        from metapool.database.format import fmi_header
        for part in database.parts:
            records, residues = reference.part_counts(part.part_id)
            if fmi_header(part.index, database.index_format) != {"record_count": records,
                                                                 "protein_residues": residues}:
                raise JobError(f"Database part {part.part_id}: its index holds other proteins than the packed "
                               "proteins of this database; the package was not built in one piece")
        return reference

    def preflight(self, spec: JobSpec, *, check_cancelled=None) -> dict:
        """Resource facts and warnings, without converting file size to peak RAM.

        check_cancelled() stops the (first, possibly hours-long) database check."""
        engine, database, _ = self._pin(spec, contents=False)
        resources = self._resources(spec, database, engine)
        database.verify(engine, check=check_cancelled)
        self._observer_resources(resources, spec, engine)
        return resources

    @staticmethod
    def _observer_resources(resources: dict, spec: JobSpec, engine: EnginePin) -> None:
        if spec.mode == "mem_replay":
            resources["observer_output_streaming"] = True
            resources["mem_protocol"] = "mem-v2"

    def _disk_reserve(self, input_bytes: int) -> tuple[int, int]:
        self.project_root.mkdir(parents=True, exist_ok=True)
        # what can really be written. Inside WSL Linux reports the room of its
        # virtual disk, which can be far more than the Windows drive under it has.
        space = room(self.project_root)
        # This is only a startup reserve. Gzip expansion and verbose result size
        # are unknown until processing; the worker rechecks free disk per stage and
        # the disk guard watches the whole run.
        reserve = start_reserve(input_bytes)
        if space.free < reserve + DISK_FLOOR:
            raise JobError(START_SPACE_MESSAGE.format(need=gib(reserve + DISK_FLOOR), free=gib(space.free),
                                                      where=space.where()))
        return space.free, reserve

    @staticmethod
    def _memory_need(memory_budget_mb: int, mode: str, database: DatabasePin, engine: EnginePin | None,
                     greedy_levels: bool = False):
        """RAM refusals of a job; they depend on the database and limit, not on the inputs."""
        from metapool.results.greedy_replay import (LOCKSTEP_MAX_INDEX_BYTES, all_parts_memory_mb,
                                                    minimum_memory_mb, part_memory_mb)
        nodes_bytes = database.taxonomy.stat().st_size
        sizes = [part.index.stat().st_size for part in database.parts]
        part_need = part_memory_mb(max(sizes), nodes_bytes)
        all_need = all_parts_memory_mb(sizes, nodes_bytes)
        # MEM and Greedy merge one part (mpmem / mpgreedy) while Kaiju searches the next.
        minimum = (minimum_memory_mb(max(sizes), nodes_bytes) if mode in ("mem_replay", "greedy_replay")
                   else part_need)
        refusals = []
        if memory_budget_mb < minimum:
            refusals.append(f"The RAM limit {memory_budget_mb / 1024:.1f} GiB is below what one database part "
                            f"needs (about {minimum / 1024:.1f} GiB); raise the limit")
        # Greedy by levels loads parts like MEM (one part is enough).
        if mode == "greedy_replay" and sum(sizes) > LOCKSTEP_MAX_INDEX_BYTES and not greedy_levels:
            if memory_budget_mb < all_need:
                refusals.append(f"Greedy over all parts keeps every part loaded and needs about "
                                f"{all_need / 1024:.1f} GiB of RAM; the limit is {memory_budget_mb / 1024:.1f} "
                                f"GiB. Raise the limit (up to the memory given to WSL) or use MEM, which loads "
                                f"parts one at a time")
            if engine is not None and engine.patchset not in SESSION_READY_LINES:
                refusals.append("This Greedy build cannot keep parts loaded; on a large database every request "
                                "would load every part again. Choose the Greedy frontier v3 build")
        return refusals, part_need, all_need, sizes

    def _greedy_levels(self) -> bool:
        from metapool.results.greedy_levels import levels_supported
        return levels_supported(getattr(self, "greedy_native", None))

    def refuse_before_import(self, memory_budget_mb: int, mode: str, database: DatabasePin,
                             engine: EnginePin | None, declared_input_bytes: int) -> None:
        """The cheap refusals of create/preflight, run before any input is copied
        into the worker, so a refused job copies nothing."""
        if isinstance(memory_budget_mb, int) and not isinstance(memory_budget_mb, bool):
            refusals = self._memory_need(memory_budget_mb, mode, database, engine, self._greedy_levels())[0]
            if refusals:
                raise JobError(refusals[0])
        self._disk_reserve(declared_input_bytes)

    def _resources(self, spec: JobSpec, database: DatabasePin, engine: EnginePin | None = None, *,
                   resuming: bool = False, prepared: bool = False) -> dict:
        """`prepared`: the job's reads are canonical already, so its start takes no room for them."""
        inputs = [Path(path) for pair in sample_inputs(spec) for path in pair if path is not None]
        input_bytes = sum(path.stat().st_size for path in inputs)
        free, reserve = self._disk_reserve(0 if prepared else input_bytes)
        available = available_memory_mb()
        warnings = ['Index (FMI) size does not prove RAM use; large inputs are not verified yet.',
                    'The RAM limit is checked every 0.1 s on the private memory of Kaiju and the merge tools together (mapped protein files are not counted); GUI and Python memory is separate and not measured yet.']
        if engine is not None and index_in_place(engine):
            # the part's index is mapped page cache, not the engine's private memory
            warnings.append("Kaiju reads each part's index in place from its file: the RAM limit does not count "
                            "those pages (page cache), the memory planned for a part does.")
        if available is not None and spec.memory_budget_mb > max(0, available - 1024):
            warnings.append('The selected budget leaves less than 1 GiB of available memory for the operating system.')
        if any(path.suffix.lower() == ".gz" for path in inputs):
            warnings.append('For gzip input the decompressed size is not known in advance.')
        if spec.mode == "mem_replay":
            warnings.append("MEM over all parts gives the same answers as single-database Kaiju in MetaPool's checks, including nr_euk 2023 in 47 parts (1.59 million reads); this does not prove it for every database. It needs the original protein records of the 20 standard amino acids; the answers of the parts are stored on disk.")
        if spec.mode == "greedy_replay":
            warnings.append("Greedy sends every query to all parts. It gives the same answers as single-database Kaiju in MetaPool's checks on small data and a medium database; on a large real database it has not been compared or timed yet. Exceeding a limit stops the job.")
        # Every mode runs Kaiju on one whole part at a time; Greedy over all parts
        # keeps every part loaded. A limit below that rejects the job up front
        # (the RSS guard would stop it later, or Greedy would fall back to loading
        # parts per request, which never finishes on a large database).
        refusals, part_need, all_need, sizes = self._memory_need(spec.memory_budget_mb, spec.mode, database, engine,
                                                                 self._greedy_levels())
        warnings.append(f"One database part needs about {part_need / 1024:.1f} GiB of RAM.")
        from .parallel_parts import parts_at_once, reserve_mb
        parallel = parts_at_once(spec.memory_budget_mb, part_need, spec.profile.threads, len(sizes))
        if spec.mode == "mem_replay":
            # MEM v2 searches this many parts at once (mem_v2_jobs.parallel_parts).
            warnings.append(f"MEM searches {parallel} of {len(sizes)} parts at once; "
                            f"{reserve_mb(spec.memory_budget_mb) / 1024:.1f} GiB of the limit is kept in reserve.")
        if spec.mode == "greedy_replay":
            warnings.append(f"Greedy over all parts keeps every part loaded: about {all_need / 1024:.1f} GiB of RAM.")
        if refusals and not resuming:
            raise JobError(refusals[0])
        # A job created before these checks keeps its pinned limit on resume.
        warnings.extend(refusals)
        return {"memory_budget_mb": spec.memory_budget_mb,
                "part_memory_mb": round(part_need), "all_parts_memory_mb": round(all_need),
                "parallel_parts": parallel if spec.mode == "mem_replay" else 1,
                "available_memory_mb": available, "free_disk_bytes": free,
                "startup_reserve_bytes": reserve, "input_bytes": input_bytes,
                "largest_index_bytes": max(sizes),
                "total_parts": len(database.parts), "warnings": warnings,
                "low_ram_certified": False, "equivalence_certified": False}

    def create(self, spec: JobSpec, *, input_provenance: dict | None = None, check_cancelled=None,
               request_key: str | None = None, output_drive: str | None = None) -> str:
        # before hashing the database and copying the reads, since on a read-only
        # file system every one of those writes fails and the first to try would decide
        # what the user is told.
        self._disk_check(self.store.work_root)
        engine, database, global_length = self._pin(spec, contents=False)
        resources = self._resources(spec, database, engine)
        # parts hashed in parallel; the pins below reuse the digests
        database.verify(engine, check=check_cancelled)
        self._observer_resources(resources, spec, engine)
        inputs = {"input1": self._file_pin(Path(spec.input1), check_cancelled)}  # Stop is seen within a file
        if spec.input2 is not None:
            inputs["input2"] = self._file_pin(Path(spec.input2), check_cancelled)
        for number, (first, second) in enumerate(spec.extra_samples, 2):
            inputs[f"sample{number}_input1"] = self._file_pin(Path(first), check_cancelled)
            if second is not None:
                inputs[f"sample{number}_input2"] = self._file_pin(Path(second), check_cancelled)
        spec_data = {"engine_build_id": spec.engine_build_id,
                     "database_root": str(Path(spec.database_root).resolve()),
                     "input1": inputs["input1"]["path"],
                     "input2": inputs.get("input2", {}).get("path"),
                     "profile": asdict(spec.profile), "memory_budget_mb": spec.memory_budget_mb,
                     "mode": spec.mode}
        if spec.extra_samples:
            # Only batches carry these keys: single-sample manifests keep the
            # exact earlier layout, so older jobs resume unchanged.
            spec_data["extra_samples"] = [[inputs[f"sample{n}_input1"]["path"],
                                           inputs.get(f"sample{n}_input2", {}).get("path")]
                                          for n in range(2, len(spec.extra_samples) + 2)]
            spec_data["sample_labels"] = sample_labels(spec)
        manifest = {"schema_version": 1, "spec": spec_data, "inputs": inputs,
                    "engine": {"build_id": engine.build_id, "root": str(engine.root),
                               "version": engine.version, "upstream_commit": engine.upstream_commit,
                               "build_kind": engine.build_kind, "patchset": engine.patchset,
                               "manifest_sha256": engine.manifest_hash,
                               "artifacts": dict(engine.hashes)},
                    "database": {"root": str(database.manifest.parent),
                                 "db_id": database.db_id,
                                 "manifest_sha256": database.manifest_sha256,
                                 "index_format": database.index_format,
                                 "taxonomy": self._file_pin(database.taxonomy),
                                 "parts": [{"id": p.part_id, **self._file_pin(p.index)}
                                           for p in database.parts],
                                 "replay_sources": [self._file_pin(path)
                                                    for path, _ in database.replay_sources]},
                    "global_db_length": global_length, "resource_preflight": resources,
                    "equivalence_certified": False,
                    "experimental": spec.mode != "monolithic"}
        if spec.mode == "greedy_replay":
            from .greedy_jobs import greedy_job_identity
            manifest["greedy_job"] = greedy_job_identity()
        if self.execution_context is not None:
            manifest["execution_context"] = copy.deepcopy(self.execution_context)
        if input_provenance is not None:
            if not isinstance(input_provenance, dict):
                raise TypeError("Input provenance must be a JSON object")
            manifest["input_provenance"] = json.loads(json.dumps(input_provenance, allow_nan=False))
            self._receipts_are_of_these_inputs(inputs, manifest["input_provenance"])
        if request_key is not None:
            # the window's name for this job (one turn of an analysis in turns), written with
            # the job itself, so that a create asked again answers this job (wsl_worker._created_for)
            manifest["request_key"] = str(request_key)
        if output_drive is not None:
            # the drive the window saves this turn's results to; a levels job keeps
            # room for that copy when it is the drive of the Linux disk (greedy_jobs._LevelGroups)
            from metapool.platform.disk import DRIVE_NAME
            if not re.fullmatch(DRIVE_NAME, str(output_drive)):
                raise JobError("Output drive must be a drive letter such as G:")
            manifest["output_drive"] = str(output_drive)
        # Reject a file changed while its snapshot was being assembled.
        engine.verify()
        database.verify(engine, check=check_cancelled)
        run_id = self.store.create(manifest)
        self._emit(run_id, RunState.PREPARED, 0, 'Job prepared')
        return run_id

    @staticmethod
    def _file_pin(path: Path, check=None) -> dict:
        resolved = path.resolve()
        return {"path": str(resolved), "sha256": sha256_file(resolved, check=check),
                "size_bytes": resolved.stat().st_size}

    @staticmethod
    def _receipts_are_of_these_inputs(inputs: dict, provenance: dict) -> None:
        """The reads pinned above are the ones the receipts speak of.

        The pins are made by hashing the copies here; a receipt says what was given and what was copied of it.
        Were a copy to change between its import and this moment, the job would search one file and the
        certificate would name another, so the two must agree on the file, its hash and its size.
        """
        samples = provenance.get("samples") or ()
        if not isinstance(samples, list) and samples != ():
            raise JobError("Input receipts are not of this job")
        for prefix, group in [("", provenance)] + [(f"sample{number}_", sample)
                                                   for number, sample in enumerate(samples, 2)]:
            if not isinstance(group, dict):
                raise JobError("Input receipts are not of this job")
            for role in ("input1", "input2"):
                pin, receipt = inputs.get(prefix + role), group.get(role)
                if (pin is None) != (receipt is None):
                    raise JobError("Input receipts are not of this job")
                if pin is None:
                    continue
                if not isinstance(receipt, dict):
                    raise JobError("Input receipts are not of this job")
                # Each thing a receipt states of the file is held to the pin's answer; one that states only
                # the name of what the user chose (`origin`) says nothing of the bytes and is taken at that.
                stated = [(receipt.get("sha256"), pin["sha256"]), (receipt.get("size_bytes"), pin["size_bytes"])]
                where = receipt.get("path", receipt.get("native_path"))
                if where is not None:
                    stated.append((Path(str(where)).resolve(), Path(pin["path"])))
                if any(said is not None and said != pinned for said, pinned in stated):
                    raise JobError("An imported input changed before the job was created")

    @staticmethod
    def _verify_file(pin: dict, label: str) -> None:
        path = Path(pin["path"])
        if not path.is_file() or path.stat().st_size != pin["size_bytes"] or sha256_file(path) != pin["sha256"]:
            raise JobError(f"Pinned {label} changed or is missing")

    def _verify_results(self, run: Path, destination: Path, mode: str) -> None:
        certificate = json.loads((destination / "completion.json").read_text(encoding="utf-8"))
        required = {"classification.tsv", "reads.jsonl", "summary.json", "report/results.sqlite",
                    "report/summary.json", "report/report.html", "report/objects.tsv",
                    "report/objects.csv", "report/taxa.tsv"}
        if mode == "greedy_replay":
            required.update({"greedy_best_scores.jsonl", "greedy_coverage.jsonl"})
        if (certificate.get("schema_version") != 1
                or not required.issubset(certificate.get("files", {}))
                or certificate.get("manifest_sha256") != sha256_file(run / "manifest.json")):
            raise JobError("Published result belongs to another configuration")
        for name, pin in certificate["files"].items():
            if not Path(pin["path"]).resolve().is_relative_to(destination.resolve()):
                raise JobError("Final result checkpoint escapes its directory")
            self._verify_file(pin, f"final {name}")

    def _completed_result(self, run_id: str) -> Path | None:
        """A completed job is delivered from its completion certificate alone.

        Showing or exporting it needs no stage, engine, database, input or free
        disk again, so a moved database, a full disk or a cancel cannot turn it
        into a failed job.
        """
        run, _ = self.store.paths(run_id)
        destination = run / "results"
        if (self.store.load(run_id).get("state") != RunState.COMPLETED.value
                or not (destination / "completion.json").is_file()):
            return None
        if (run / "release.json").exists():
            # delivered, verified in the window's copy and then deleted here, all but the
            # certificate (wsl_worker.release_run): the window opens its copy, and an export from
            # Linux is refused. Completed stays completed.
            return destination / "classification.tsv"
        self._verify_results(run, destination, self.store.manifest(run_id)["spec"]["mode"])
        return destination / "classification.tsv"

    def finished_database(self, manifest: dict) -> DatabasePin:
        """The database a finished job ran with, for its taxonomy (a comparison with another Kaiju output). Its indexes are not read
        again, and the copies of the reads are not asked for: a finished job does not keep them."""
        database = DatabaseCatalog.pin(manifest["database"]["root"], self.registry.pin(manifest["engine"]["build_id"]), contents=False)
        if database.manifest_sha256 != manifest["database"]["manifest_sha256"]:
            raise JobError("The database changed since the analysis")
        if database.names is None:      # the files themselves were checked with the pin
            raise JobError("The database of this analysis has no taxonomy names")
        return database

    def _restore(self, run_id: str):
        manifest = self.store.manifest(run_id)
        if manifest.get("execution_context") != self.execution_context:
            raise JobError("Cannot execute or resume: the pinned execution context changed")
        data = manifest["spec"]
        if data.get("mode") not in MODES:  # a mode of an older version: its results still open
            raise JobError(f"This job's mode ({data.get('mode')}) is no longer supported; its finished "
                           "results still open, but it cannot be resumed. Start a new job")
        spec = JobSpec(**dict(data, profile=KaijuProfile(**data["profile"]),
                              extra_samples=tuple(tuple(pair) for pair in data.get("extra_samples", ())),
                              sample_labels=tuple(data.get("sample_labels", ()))))
        engine, database, global_length = self._pin(spec, check=self._check_cancelled)
        if (engine.manifest_hash != manifest["engine"]["manifest_sha256"]
                or dict(engine.hashes) != manifest["engine"]["artifacts"]):
            raise JobError("Cannot resume: the pinned engine build changed")
        if database.manifest_sha256 != manifest["database"]["manifest_sha256"]:
            raise JobError("Cannot resume: the pinned database package changed")
        actual_parts = [{"id": p.part_id, **self._file_pin(p.index)} for p in database.parts]
        if actual_parts != manifest["database"]["parts"] or global_length != manifest["global_db_length"]:
            raise JobError("Cannot resume: the pinned database parts or context changed")
        actual_sources = [self._file_pin(path) for path, _ in database.replay_sources]
        if ("replay_sources" in manifest["database"] and actual_sources != manifest["database"]["replay_sources"]
                or spec.mode in {"mem_replay", "greedy_replay"} and "replay_sources" not in manifest["database"]):
            raise JobError("Cannot resume: the pinned prepared proteins or ordinal ledger changed")
        if spec.mode == "greedy_replay":
            from .greedy_jobs import greedy_job_identity
            if manifest.get("greedy_job") != greedy_job_identity():
                raise JobError("Cannot resume: the pinned Greedy checkpoint protocol changed")
        for name, pin in manifest["inputs"].items():
            self._verify_file(pin, name)
        # a job stopped when its files were the largest keeps them, and needs no room for its reads again
        prepared = (self.store.paths(run_id)[1] / "inputs" / "checkpoint.json").is_file()
        self._resources(spec, database, engine, resuming=True, prepared=prepared)
        return manifest, spec, engine, database

    def cancel(self) -> None:
        with self._guard:
            if self._active_run is None:
                return
            self._cancel.set()
            runner = self._runner
        if runner is not None:
            runner.cancel()

    def _check_cancelled(self) -> None:
        if self._cancel.is_set():
            raise ProcessCancelled("Analysis was cancelled")

    def _emit(self, run_id: str, state: RunState, completed: int, message: str,
              result: Path | None = None) -> None:
        saved = self.store.update(run_id, state=state.value, completed_parts=completed,
                                  result_path=str(result) if result is not None else None)
        if self.on_progress is not None:
            # A disconnected UI must not destroy a valid worker checkpoint.
            try:
                self.on_progress(ProgressEvent(state, completed, saved["total_parts"], message, result))
            except Exception:
                pass

    @staticmethod
    def _disk_check(path: Path) -> None:
        # A run's workspace is created when the run starts, so ask the nearest folder
        # that exists: a path that is not there yet must not read as a full or
        # read-only disk.
        probe = Path(path)
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        # below the floor the disk guard would stop the job at once, so a stage
        # does not begin there; the same words, and inside WSL the Windows drive under
        # the Linux disk counts too (before: 32 MiB of Linux's own free space).
        space = room(probe)
        if space.free < DISK_FLOOR:
            raise low_space_error(space)
        # the Linux file system can turn read-only under a running job — the
        # kernel does that to an ext4 volume the moment it finds damage. Every write
        # then fails with EROFS, and without this the first one to try decided what
        # the user was told. Refusing here names the cause instead, and a job that
        # refuses has changed nothing. On Linux access(W_OK) answers EROFS for a
        # read-only mount, so no probe file is written in the hot path.
        if not os.access(probe, os.W_OK):
            raise JobError(READ_ONLY_MESSAGE)

    @staticmethod
    def _remove_owned_temporary(path: Path, parent: Path) -> None:
        # Resolve before recursive deletion, including Windows junctions. Only
        # the two disposable staging directories created by this worker qualify.
        resolved, boundary = path.resolve(), parent.resolve()
        if resolved.parent != boundary or path.name not in {"inputs.partial", "results.partial"}:
            raise JobError("Temporary directory escapes the analysis workspace")
        if path.exists():
            shutil.rmtree(resolved)

    @staticmethod
    def _display_names(manifest: dict, spec: JobSpec) -> list[str] | None:
        """Names the user knows: batch labels, else the original Windows file name."""
        if spec.sample_labels:
            return list(spec.sample_labels)
        origin = (manifest.get("input_provenance") or {}).get("input1", {}).get("origin")
        if not isinstance(origin, str) or not origin:
            return None
        return [PureWindowsPath(origin).name if "\\" in origin else Path(origin).name]

    def _prepare_inputs(self, work: Path, spec: JobSpec, display_names: list[str] | None = None) -> dict:
        ready = work / "inputs"
        checkpoint = ready / "checkpoint.json"
        if ready.exists():
            prepared = json.loads(checkpoint.read_text(encoding="utf-8"))
            expected_files = {"reads1", "metadata"} | ({"reads2"} if spec.input2 is not None else set())
            objects = prepared.get("objects")
            if (prepared.get("schema_version") != 1 or set(prepared.get("files", {})) != expected_files
                    or isinstance(objects, bool) or not isinstance(objects, int)
                    or not 0 < objects <= 999999999999):
                raise JobError("Prepared input checkpoint has an incompatible schema or pair mode")
            counts = prepared.get("sample_objects")
            if spec.extra_samples and (not isinstance(counts, list) or len(counts) != len(spec.extra_samples) + 1
                                       or sum(counts) != objects) or not spec.extra_samples and counts is not None:
                raise JobError("Prepared input checkpoint belongs to another sample batch")
            for name, pin in prepared["files"].items():
                if Path(pin["path"]).parent.resolve() != ready.resolve():
                    raise JobError("Prepared input checkpoint escapes its directory")
                self._verify_file(pin, f"prepared {name}")
            return prepared
        temporary = work / "inputs.partial"
        if temporary.exists():
            self._remove_owned_temporary(temporary, work)
        temporary.mkdir()
        try:
            try:
                counts = canonicalize_samples(sample_inputs(spec), destination=temporary / "reads1.fna",
                                              destination2=temporary / "reads2.fna" if spec.input2 is not None else None,
                                              metadata=temporary / "reads.jsonl", check_cancelled=self._check_cancelled)
            except InputFormatError as error:
                # A worker reads imported copies (input.reads); name the user's file instead.
                label = (display_names or sample_labels(spec))[error.sample - 1]
                role = f" ({error.role})" if spec.input2 is not None else ""
                raise JobError(f"File “{label}”{role}: " + str(error).replace(error.file_name, label)) from error
            count = sum(counts)
            empty = [label for label, number in zip(sample_labels(spec), counts) if number < 1]
            if empty:
                raise JobError("The input contains no reads or read pairs" +
                               (": " + ", ".join(empty) if spec.extra_samples else ""))
            files = {"reads1": self._file_pin(temporary / "reads1.fna"),
                     "metadata": self._file_pin(temporary / "reads.jsonl")}
            if spec.input2 is not None:
                files["reads2"] = self._file_pin(temporary / "reads2.fna")
            for pin in files.values():
                pin["path"] = str(ready / Path(pin["path"]).name)
            prepared = {"schema_version": 1, "objects": count, "files": files}
            if spec.extra_samples:
                prepared["sample_objects"] = counts
            fsync_paths(path for path in temporary.rglob("*") if path.is_file())
            atomic_json(temporary / "checkpoint.json", prepared)
            self._check_cancelled()
            publish_directory(temporary, ready, check_cancelled=self._check_cancelled)
            return prepared
        except Exception:
            self._remove_owned_temporary(temporary, work)
            raise

    def _validate_output(self, path: Path, objects: int, work: Path) -> dict:
        """Every object is there once, in whatever order the threads wrote them. A byte for each is kept in memory
        (a table of SQLite before): 12 MB for the 11.7 million pairs of the largest analysis so far."""
        seen = bytearray(objects + 1)
        count = classified = 0
        for result in parse_results(path):
            self._check_cancelled()
            match = re.fullmatch(r"mp([0-9]{12})", result.object_id)
            if not match or not 1 <= (ordinal := int(match[1])) <= objects:
                raise JobError(f"Engine output has an unknown object {result.object_id}")
            if seen[ordinal]:
                raise JobError(f"Engine output repeats object {result.object_id}")
            seen[ordinal] = 1
            count += 1
            classified += result.status == "C"
        if count != objects:
            raise JobError(f"Incomplete engine output: expected {objects} objects, found {count}")
        return {"objects": count, "classified": classified}

    @staticmethod
    def _object_ids(objects: int):
        return (f"mp{ordinal:012d}" for ordinal in range(1, objects + 1))

    def _validate_part(self, path: Path, objects: int, work: Path, *, part_id: str) -> dict:
        return self._validate_output(path, objects, work)

    def _part_checkpoint(self, path: Path, part_id: str, objects: int, work: Path) -> dict | None:
        if not path.exists():
            return None
        checkpoint = json.loads(path.read_text(encoding="utf-8"))
        if (checkpoint.get("schema_version") != 1 or checkpoint.get("part_id") != part_id
                or checkpoint.get("objects") != objects):
            raise JobError("Part checkpoint identity or read count changed")
        if checkpoint.get("protocol") == "kaiju-mem-observer-v1":  # a checkpoint of MEM v1, which is gone
            raise JobError("Part checkpoint uses an incompatible search protocol")
        output = Path(checkpoint["output"]["path"])
        expected_output = work / "parts" / (path.name.split(".", 1)[0] + ".tsv")
        if output.resolve() != expected_output.resolve():
            raise JobError("Part checkpoint output escapes its directory")
        self._verify_file(checkpoint["output"], f"completed part {part_id}")
        self._validate_part(output, objects, work, part_id=part_id)
        return checkpoint

    def execute(self, run_id: str, *, cancel_event: threading.Event | None = None) -> Path:
        if cancel_event is not None and not isinstance(cancel_event, threading.Event):
            raise TypeError("Owned analysis cancellation must be a threading.Event")
        with self._guard:
            if self._active_run is not None:
                raise JobError("This controller is already executing an analysis")
            self._active_run = run_id
            previous_cancel = self._cancel
            if cancel_event is None:
                self._cancel.clear()
            else:
                # An external owner resets this token before dispatch. Never
                # erase its cancellation while this job acquires ownership.
                self._cancel = cancel_event
        completed = 0
        owns_lock = False
        guard = None

        def explained(caught: Exception) -> Exception:
            """What stopped the job, in the words the window shows."""
            if isinstance(caught, OSError) and caught.errno == errno.EROFS:
                # on a read-only file system every write from here on fails,
                # the record of the failure included, so the raised error is the
                # only thing the window gets to show. Say what happened in it.
                return JobError(READ_ONLY_MESSAGE)
            if getattr(caught, "low_space", None) is None:
                if guard is not None and guard.low is not None:
                    # the disk guard stopped the job; whatever the stopped engines
                    # raised follows from that. The job stays resumable.
                    return low_space_error(guard.low)
                if isinstance(caught, OSError) and caught.errno == errno.ENOSPC:
                    return low_space_error(_room_now(self.store.work_root))
            return caught

        @contextmanager
        def failure_recorded():
            """A failure is written down while the job is still held: once it was let go another window could go on
            with it, and this run's end was written over that one's."""
            try:
                yield
            except Exception as caught:
                error = explained(caught)
                state = RunState.CANCELLED if isinstance(error, ProcessCancelled) else RunState.FAILED
                try:
                    if owns_lock:
                        saved = self.store.update(run_id, error=f"{type(error).__name__}: {error}")
                        # The parts a MEM search has folded are in the record already (it says so as it goes,
                        # while `completed` here counts whole searches): a stop never reports fewer than that.
                        done = max(completed, saved.get("completed_parts") or 0)
                        self._emit(run_id, state, done,
                                   'Job cancelled; completed parts are kept' if state == RunState.CANCELLED
                                   else f"Analysis stopped: {error}")
                except (OSError, ValueError, JobError):
                    pass
                if error is caught:
                    raise
                raise error from caught
        try:
            self._check_cancelled()
            with self.store.acquire(run_id), failure_recorded():
                delivered = self._completed_result(run_id)
                if delivered is not None:
                    return delivered
                if self.store.load(run_id).get("state") == RunState.COMPLETED.value:
                    # Finished, and its certificate is gone - taken away from outside, since a finished job
                    # keeps it (a released one too). Searching again would write over the results of a job
                    # that is done, and leave it failed if that search broke off: say what is missing instead.
                    raise JobError("This analysis is finished, but its completion certificate is missing: "
                                   "nothing was searched again. Export or show it from the copy you have, "
                                   "or start the analysis anew.")
                owns_lock = True
                run, work = self.store.paths(run_id)
                # the engines of a run whose MetaPool was killed outright, before anything is checked: while
                # they go on they hold the memory and fill the disk that the checks ask for
                left = stop_left_behind(run, work)
                if left:
                    (run / "logs").mkdir(exist_ok=True)
                    with (run / "logs" / "left-behind.jsonl").open("a", encoding="utf-8", newline="\n") as log:
                        log.write(json.dumps({"stopped": left, "time": utc_now()}, ensure_ascii=False) + "\n")
                manifest, spec, engine, database = self._restore(run_id)
                self._check_cancelled()
                # the disk is watched for the whole run. Below the floor the guard
                # stops the job as the Stop button does, while there is still room to
                # record it: a Linux disk that fills up turns read-only.
                guard = DiskGuard([work, run], self.cancel).start()
                self._disk_guard = guard   # a levels group it stopped is planned smaller
                if windows_drive_unknown():
                    self._emit(run_id, RunState.RUNNING, 0, UNKNOWN_DRIVE_MESSAGE)
                runner = _LoggedRunner(self.store, run_id, cancel_event=self._cancel,
                                       memory_limit_mb=spec.memory_budget_mb)
                with self._guard:
                    self._runner = runner
                adapter = self.adapter_factory(engine, runner)
                mem_v2 = spec.mode == "mem_replay"  # MEM over parts is MEM v2 only
                if mem_v2:
                    if self.mem_v2 is None:  # refused before any input is prepared
                        raise JobError("This runtime has no pinned MEM v2 coordinator (mpmem); "
                                       "install the current MetaPool Linux packages")
                    adapter.inspect_engine(required_mem_lengths=True)
                if spec.mode == "greedy_replay":
                    adapter.inspect_engine(required_greedy_frontier=True)
                self._check_native_residues(spec, database, mem_v2, adapter)
                self.store.update(run_id, error=None)
                self._emit(run_id, RunState.RUNNING, 0, 'Checking and preparing input files')
                prepared = self._prepare_inputs(work, spec, self._display_names(manifest, spec))
                objects = prepared["objects"]
                reference = None
                if spec.mode == "greedy_replay":
                    self._emit(run_id, RunState.RUNNING, 0, 'Checking protein records and global order')
                    # Packed parts read through mmap; no protein copy in SQLite.
                    reference = self._protein_reference(database)
                # The parts of this analysis are its own: a link there would take the checkpoints of another
                # analysis (the same database and as many reads: its answers would pass for these reads').
                for folder in (work / "parts", run / "logs"):
                    if folder.is_symlink():
                        raise JobError(f"The folder {folder.name} of this analysis is a link, not a folder of its own")
                    folder.mkdir(exist_ok=True)
                greedy_chunks = None
                mem_v2_result = None
                if mem_v2:
                    from .mem_v2_jobs import run_mem_v2
                    mem_v2_result = run_mem_v2(self, run_id, run, work, spec, database, adapter, prepared)
                    completed = len(database.parts)
                elif spec.mode == "greedy_replay":
                    from .greedy_jobs import run_chunks
                    greedy_chunks = run_chunks(self, run_id, run, work, manifest, spec,
                                               database, reference, adapter, prepared)
                    completed = len(database.parts)
                else:
                    outputs = {}
                    for number, part in enumerate(database.parts, 1):
                        self._check_cancelled()
                        checkpoint_path = work / "parts" / f"{number:06d}.checkpoint.json"
                        checkpoint = self._part_checkpoint(checkpoint_path, part.part_id, objects, work)
                        if checkpoint is None:
                            self._disk_check(work)
                            if sha256_file(part.index) != part.sha256:
                                raise JobError(f"Pinned database part {part.part_id} changed")
                            output = work / "parts" / f"{number:06d}.tsv"
                            partial = work / "parts" / f"{number:06d}.partial.tsv"
                            # These paths belong to this job and lack a committed
                            # checkpoint, so a interrupted attempt can be restarted.
                            partial.unlink(missing_ok=True)
                            output.unlink(missing_ok=True)
                            self._emit(run_id, RunState.RUNNING, completed,
                                       f"Searching part {number} of {len(database.parts)}")
                            params = {"index": part.index, "nodes": database.taxonomy,
                                      "reads": prepared["files"]["reads1"]["path"],
                                      "reads2": prepared["files"].get("reads2", {}).get("path"),
                                      "output": partial, "profile": spec.profile,
                                      "log_prefix": run / "logs" / f"{number:06d}"}
                            adapter.run_partition(**params)
                            summary = self._validate_part(partial, objects, work, part_id=part.part_id)
                            self._check_cancelled()
                            with partial.open("r+b") as stream:
                                os.fsync(stream.fileno())
                            replace_with_retry(partial, output)
                            checkpoint = {"schema_version": 1, "part_id": part.part_id,
                                          **summary, "output": self._file_pin(output),
                                          "completed_at": utc_now()}
                            atomic_json(checkpoint_path, checkpoint)
                        completed += 1
                        outputs[part.part_id] = checkpoint["output"]["path"]
                        self._emit(run_id, RunState.RUNNING, completed,
                                   f"Parts completed: {completed} of {len(database.parts)}")
                self._check_cancelled()
                engine.verify()
                database.verify(engine, check=self._check_cancelled)
                for name, pin in manifest["inputs"].items():
                    self._verify_file(pin, name)
                self._emit(run_id, RunState.FINALIZING, completed, 'Preparing final tables')
                destination = run / "results"
                if destination.exists():
                    self._verify_results(run, destination, spec.mode)
                    result_path = destination / "classification.tsv"
                    summary = json.loads((destination / "summary.json").read_text(encoding="utf-8"))
                else:
                    self._disk_check(work)
                    temporary = run / "results.partial"
                    if temporary.exists():
                        self._remove_owned_temporary(temporary, run)
                    temporary.mkdir()
                    state_path = work / "reduction.sqlite"
                    state_path.unlink(missing_ok=True)

                    def checked_ids():
                        for ordinal in range(1, objects + 1):
                            self._check_cancelled()
                            yield f"mp{ordinal:012d}"

                    def cancellation_filter(result):
                        self._check_cancelled()
                        return result

                    if spec.mode == "greedy_replay":
                        from .greedy_jobs import collect_chunks
                        reduction = collect_chunks(greedy_chunks, temporary, self._check_cancelled)
                        self._validate_output(temporary / "classification.tsv", objects, work)
                    elif mem_v2_result is not None:
                        from metapool.results.mem_replay import MemReplaySummary
                        shutil.copyfile(mem_v2_result, temporary / "classification.tsv")
                        checked = self._validate_output(temporary / "classification.tsv", objects, work)
                        reduction = MemReplaySummary(checked["objects"], checked["classified"], len(database.parts))
                    else:
                        indexed = None
                        if database.names is not None:
                            # The shared taxonomy index of the reports (validated once).
                            from metapool.results.taxonomy import Taxonomy
                            from metapool.results.taxonomy_cache import TaxonomyCacheError, cached_taxonomy
                            try:
                                indexed = Taxonomy.from_index(cached_taxonomy(
                                    database.taxonomy, database.names, self.store.work_root / "_taxonomy-cache",
                                    self._check_cancelled))
                            except (TaxonomyCacheError, ValueError) as error:
                                raise JobError(f"Pinned taxonomy is invalid: {error}") from error
                        try:
                            reduction = reduce_outputs(outputs, database.taxonomy, checked_ids(),
                                                       [p.part_id for p in database.parts],
                                                       temporary / "classification.tsv", state_path,
                                                       result_filter=cancellation_filter, taxonomy=indexed)
                        finally:
                            if indexed is not None:
                                indexed.close()
                    shutil.copyfile(prepared["files"]["metadata"]["path"], temporary / "reads.jsonl")
                    summary = {"schema_version": 1, "run_id": run_id,
                               "objects": reduction.objects, "classified": reduction.classified,
                               "unclassified": reduction.objects - reduction.classified,
                               "parts": reduction.parts, "mode": spec.mode,
                               "search_mode": spec.profile.mode,
                               "metric": "match_length" if spec.profile.mode == "mem" else "score",
                               "experimental": manifest["experimental"],
                               "equivalence_certified": False, "low_ram_certified": False,
                               "engine_build_id": engine.build_id,
                               "database_id": database.db_id, "completed_at": utc_now(),
                               "mapping": "reads.jsonl", "classification": "classification.tsv"}
                    atomic_json(temporary / "summary.json", summary)
                    # the reports and Kaiju's files, several at a time where the limit allows
                    from .final_tables import FinalTables, write_tables
                    batch = write_tables(
                        FinalTables(results=temporary, profile_mode=spec.profile.mode, paired=spec.input2 is not None,
                                    names=database.names, nodes=database.taxonomy,
                                    provenance={"engine": manifest["engine"], "database": manifest["database"],
                                                "profile": manifest["spec"]["profile"],
                                                "manifest_sha256": sha256_file(run / "manifest.json")},
                                    experimental=manifest["experimental"], execution_mode=spec.mode,
                                    postprocess=self.postprocess,
                                    taxonomy_cache=self.store.work_root / "_taxonomy-cache",
                                    labels=tuple(sample_labels(spec)) if spec.extra_samples else ("MetaPool " + run_id,),
                                    objects=tuple(prepared["sample_objects"]) if spec.extra_samples else ()),
                        reads=objects, threads=spec.profile.threads, limit_mb=spec.memory_budget_mb,
                        free_mb=available_memory_mb(), log=run / "logs" / "helpers.stderr.log",
                        check=self._check_cancelled,
                        tell=lambda message: self._emit(run_id, RunState.FINALIZING, completed, message))
                    if batch is not None:
                        summary["batch"] = batch
                        atomic_json(temporary / "summary.json", summary)
                    # time and memory per stage, for the run log of the saved folder.
                    from .resources import summarize
                    atomic_json(temporary / "resources.json", summarize(
                        run / "commands.jsonl", memory_budget_mb=spec.memory_budget_mb,
                        parallel_parts=(manifest.get("resource_preflight") or {}).get("parallel_parts")))
                    files = {}
                    artifacts = [path for path in temporary.rglob("*") if path.is_file()]
                    for artifact, pin in zip(artifacts, parallel_files(  # several at once
                            lambda path: self._file_pin(path, self._check_cancelled), artifacts)):
                        relative = artifact.relative_to(temporary)
                        pin["path"] = str(destination / relative)
                        files[relative.as_posix()] = pin
                    fsync_paths(path for path in temporary.rglob("*") if path.is_file())
                    atomic_json(temporary / "completion.json",
                                {"schema_version": 1,
                                 "manifest_sha256": sha256_file(run / "manifest.json"), "files": files})
                    # the names and the tree the tables were made from are the pinned ones: the report reads them
                    # after the last look at the database, and holds them against themselves only (contents=False
                    # hashes the taxonomy, the names and the manifest, not the hundreds of GB of the parts)
                    database.verify(engine, contents=False, check=self._check_cancelled)
                    self._check_cancelled()
                    publish_directory(temporary, destination, check_cancelled=self._check_cancelled)
                    result_path = destination / "classification.tsv"
                self.store.update(run_id, objects=summary["objects"], classified=summary["classified"],
                                  unclassified=summary["unclassified"], error=None,
                                  report_path=str(destination / "report"),
                                  html_report=str(destination / "report" / "report.html"),
                                  objects_tsv=str(destination / "report" / "objects.tsv"),
                                  objects_csv=str(destination / "report" / "objects.csv"),
                                  taxa_tsv=str(destination / "report" / "taxa.tsv"))
                self._emit(run_id, RunState.COMPLETED, completed, 'Analysis completed', result_path)
                return result_path
        except Exception as caught:
            error = explained(caught)   # the job's lock itself could not be taken or let go
            if error is caught:
                raise
            raise error from caught
        finally:
            if guard is not None:
                guard.close()
                self._disk_guard = None
            with self._guard:
                self._active_run = self._runner = None
                self._cancel = previous_cancel
