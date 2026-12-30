"""Whole-input Greedy jobs with bounded native preparation and atomic chunks.

A chunk certifies all its objects and every native request against ALL parts.
Only complete chunks are reusable. An interrupted frontier restarts that chunk;
the earlier chunks, original input and selected engine are never rewritten.
These are correctness checkpoints, not a measured whole-application RAM bound.
"""

from dataclasses import asdict, dataclass, replace
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import threading
import time

from metapool.core.files import folder_id, publish_directory, set_aside
from metapool.core.models import KaijuProfile, RunState
from metapool.database.catalog import DatabasePin
from metapool.engines.kaiju.adapter import KaijuAdapter
from metapool.engines.kaiju.output import parse_results
from metapool.engines.kaiju.registry import STORE_MIN_BYTES, EnginePin, EngineRegistry, known_digests, sha256_file
from metapool.platform.disk import FLOOR as DISK_FLOOR, gib, planning_room, room, shown_drive, volume_of
from metapool.results.greedy_native import (NativeCoordinator, NativeInput, NativePrepareRefused, PREPARE_LOGS,
                                            native_prepare, native_supported, prepare_supported)
from metapool.results.greedy_replay import all_parts_memory_mb, prepare_greedy, replay_protocol, run_greedy_parts
from metapool.results.packed_reference import PackedReference
from . import helpers
from .levels_room import LISTING_PER_OBJECT, LevelsCut, chunks_that_fit, cut_passes, to_come
from .read_ahead import FinishedParts
from .store import JobError, RunStore, atomic_json, fsync_paths, utc_now

JOB_PROTOCOL = "metapool-greedy-chunks-v2"
CHUNK_OBJECTS = 256  # = GreedyLimits.max_objects; each chunk runs one native -P preparation
# v2: a chunk also ends when its records reach this many bytes, so long
# (Nanopore) reads make smaller chunks and the per-chunk search bounds of the
# coordinators (rounds, candidates, match nodes) keep their meaning. 256 short
# reads (2 x 150 bp) are ~92 KiB, so short-read chunks still hold 256 objects. Long reads
# needed ~2 frontier requests per base; real 2 x 250 bee metagenome reads
# needed up to 6.3 (0.24–0.87 M per chunk on the medium database), so the bounds
# (GreedyLimits) were raised, not the chunks made smaller: that would change the job identity
# and refuse every resume.
# A single record larger than this is a chunk of its own. Boundaries depend only
# on the input, so a resumed job finds the same chunks.
CHUNK_SEQUENCE_BYTES = 128 * 1024
MAX_RECORD_BYTES = 1024 * 1024
MAX_CHUNK_BYTES = 8 * 1024 * 1024
ARTIFACTS = ("classification.tsv", "greedy_best_scores.jsonl", "greedy_coverage.jsonl")


def greedy_job_identity() -> dict:
    """The chunking pinned in a Greedy job's manifest; another value refuses resume."""
    return {"protocol": JOB_PROTOCOL, "chunk_objects": CHUNK_OBJECTS, "chunk_sequence_bytes": CHUNK_SEQUENCE_BYTES,
            "max_record_bytes": MAX_RECORD_BYTES, "max_chunk_bytes": MAX_CHUNK_BYTES}


@dataclass(frozen=True)
class GreedyChunks:
    root: Path
    objects: int
    classified: int
    parts: int
    firsts: tuple = ()  # first object of every chunk, in order (v2 chunks vary in size)


def _record(stream, expected, check):
    check()
    header = stream.readline(64)
    sequence = stream.readline(MAX_RECORD_BYTES + 1)
    if header != (">" + expected + "\n").encode("ascii"):
        raise JobError("Canonical Greedy input identity/order changed")
    if len(sequence) > MAX_RECORD_BYTES or not sequence.endswith(b"\n"):
        raise JobError("Greedy input record exceeds its supported bound; no sequence was truncated")
    return header + sequence


def _inventory(folder, check):
    inventory = {}
    for path in sorted(folder.rglob("*")):
        check()
        if path.is_symlink():
            raise JobError("Greedy checkpoint contains a symlink")
        if path.is_file() and path != folder / "checkpoint.json":
            inventory[path.relative_to(folder).as_posix()] = {
                "sha256": sha256_file(path), "size_bytes": path.stat().st_size}
    return inventory


# what a chunk is made from, in the order it is made. In Greedy by levels none of
# it is read once levels-input.tsv is written and pinned (NativeCoordinator.write_input).
PREPARATION_FILES = ("reads1.fna", "reads2.fna", "preparation.tsv",
                     "prepared.sqlite", "prepared.sqlite-journal", "prepared.sqlite-wal", "prepared.sqlite-shm",
                     *PREPARE_LOGS)


def _drop_preparation(folder) -> None:
    """Remove a levels chunk's preparation once its input is written and pinned.

    Measured at the peak of a levels job on real 2x250 reads, per read pair: the prepared
    SQLite 26.8 KB, Kaiju's preparation 4.1 KB, the chunk's reads 0.5 KB: most of the
    ~40 KB there would be with them.
    """
    for name in PREPARATION_FILES:
        path = folder / name
        if path.is_symlink():
            raise JobError("Greedy chunk preparation contains a symlink")
        path.unlink(missing_ok=True)


def _note_prepare_refusal(run, first, last, refusal) -> None:
    """A chunk `mpgreedy prepare` did not accept, read by the Python instead: one line in
    logs/greedy-native-prepare.jsonl. Kaiju never wrote such a preparation in any check."""
    logs = Path(run) / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    with (logs / "greedy-native-prepare.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"first": first, "last": last, "refused": str(refusal)[-1000:],
                                 "read_by": "prepare_greedy", "at": utc_now()}, sort_keys=True) + "\n")


def _drop_intermediates(folder, check) -> dict:
    """What a chunk that is being published does not need again.

    Only ARTIFACTS and checkpoint.json are ever read from a published chunk:
    `_validate_artifacts` when a resume checks it, `collect_chunks` when the job
    gathers its answer. Everything else is the preparation the chunk was made from,
    and it is large — measured on real 2x250 reads, a chunk kept 38.9 KB per read
    pair and 99 % of it is this (`prepared.sqlite` alone is 70 %, holding 20 diagonal
    and 380 substitution rows per read). It was kept only because the checkpoint
    pinned every file in the folder, so a resume refused a chunk whose inventory had
    changed; dropping it here, before that inventory is taken, keeps the rule exactly
    as strong — whatever is present is still proved to be what was left there.

    This runs after the artifacts are validated and before the checkpoint is written,
    so a stop in the middle leaves the chunk unpublished and it is simply redone.
    """
    removed = {"files": 0, "bytes": 0}
    for path in sorted(folder.iterdir(), reverse=True):
        check()
        if path.is_symlink():
            raise JobError("Greedy checkpoint contains a symlink")
        if path.name in ARTIFACTS or path.name == "checkpoint.json":
            continue
        if path.is_dir():
            for inner in path.rglob("*"):
                if inner.is_file():
                    removed["files"] += 1
                    removed["bytes"] += inner.stat().st_size
            shutil.rmtree(path)
        else:
            removed["files"] += 1
            removed["bytes"] += path.stat().st_size
            path.unlink()
    return removed


def _validate_artifacts(folder, first, last, parts, check, protocol):
    expected_ids = {f"mp{n:012d}" for n in range(first, last + 1)}
    results = {}
    for row in parse_results(folder / "classification.tsv"):
        check()
        if row.object_id not in expected_ids or row.object_id in results:
            raise JobError("Greedy chunk has unknown/repeated classification objects")
        results[row.object_id] = row
    if set(results) != expected_ids:
        raise JobError("Greedy chunk classification coverage is incomplete")
    for name in ARTIFACTS[1:]:
        seen = set()
        with (folder / name).open("rb") as stream:
            while line := stream.readline(65537):
                check()
                if len(line) > 65536 or not line.endswith(b"\n"):
                    raise JobError("Greedy chunk has an oversized/truncated diagnostic record")
                row = json.loads(line)
                object_id = row.get("object_id")
                if object_id not in expected_ids or object_id in seen:
                    raise JobError("Greedy chunk diagnostic coverage is inconsistent")
                seen.add(object_id)
                if name == "greedy_coverage.jsonl":
                    queries = row.get("queries")
                    if (row.get("protocol") != protocol or row.get("parts") != list(parts)
                            or type(queries) is not int or queries < 1
                            or row.get("part_requests") != queries * len(parts)):
                        raise JobError("Greedy object did not acknowledge every selected part")
                else:
                    answer = results[object_id]
                    if (row.get("status"), row.get("taxid"), row.get("metric")) != (
                            answer.status, answer.taxid, answer.metric):
                        raise JobError("Greedy latent-score record disagrees with classification")
                    score, length = row.get("latent_score"), row.get("query_length")
                    if (type(score) is not int or score < 0
                            or answer.status == "C" and score != answer.metric
                            or length is None and score != 0
                            or length is not None and (type(length) not in {int, float}
                                or not math.isfinite(length) or length < 0)):
                        raise JobError("Greedy latent score/query length has incompatible semantics")
        if seen != expected_ids:
            raise JobError("Greedy chunk diagnostic coverage is incomplete")
    return sum(row.status == "C" for row in results.values())


def _remove_partial(path, root):
    resolved, boundary = path.resolve(), root.resolve()
    if (resolved.parent != boundary or path.is_symlink()
            or not re.fullmatch(r"[0-9]{12}\.partial", path.name)):
        raise JobError("Greedy temporary directory escapes its owned workspace")
    if path.exists():
        shutil.rmtree(resolved)


STUB_PROTEIN = b">stub_1\nACDEFGHIKLMNPQRSTVWY\n"
STUB_NODES = b"1\t|\t1\t|\tno rank\t|\n"


def _preparation_inputs(controller, adapter, parts, database):
    """(index, nodes) for the native -P preparation of every chunk.

    The -P export (frontier patch, ConsumerThread.cpp) is written right after a
    read is translated and split into scored fragments, before any FM-index
    search or taxonomy lookup; kaiju still loads both files at start. A tiny
    index built once by the same engine (one protein, a root-only nodes.dmp)
    keeps each chunk from loading a database part (tens of GB for nr_euk).
    Without a builder or work folder the first part is used as before.
    """
    store = getattr(controller, "store", None)
    if store is None or not hasattr(adapter, "build_index"):
        return next(iter(parts.values())), database.taxonomy
    engine = adapter.engine
    folder = store.work_root / "_greedy-prep-stub" / f"{engine.build_id}-{engine.manifest_hash[:16]}"
    index, nodes, manifest = folder / "stub.fmi", folder / "nodes.dmp", folder / "stub.json"
    seen = folder_id(folder)
    if seen is not None:  # looked for first: it is published whole (as in taxonomy_cache.cached_taxonomy)
        try:
            pin = json.loads(manifest.read_text(encoding="utf-8"))
            if sha256_file(index) == pin.get("fmi_sha256") and sha256_file(nodes) == pin.get("nodes_sha256"):
                return index, nodes
        except (OSError, ValueError, AttributeError):
            pass  # a stub cut short or without a file is built again
        if not set_aside(folder, seen):
            return _preparation_inputs(controller, adapter, parts, database)
    staging = folder.with_name(folder.name + ".partial-" + os.urandom(4).hex())
    staging.mkdir(parents=True)
    (staging / "stub.faa").write_bytes(STUB_PROTEIN)
    (staging / "nodes.dmp").write_bytes(STUB_NODES)
    adapter.build_index(proteins=staging / "stub.faa", prefix=staging / "stub", log_prefix=staging / "build")
    atomic_json(staging / "stub.json", {"schema_version": 1, "engine_build_id": engine.build_id,
                                        "fmi_sha256": sha256_file(staging / "stub.fmi"),
                                        "nodes_sha256": sha256_file(staging / "nodes.dmp")})
    try:
        os.replace(staging, folder)
    except OSError:
        if not manifest.exists():  # another job published it first
            raise
        shutil.rmtree(staging)
    return index, nodes


def _native_fits(adapter, parts, nodes) -> bool:
    """mpgreedy keeps every part loaded; it runs only when all of them fit the budget."""
    budget = getattr(adapter, "greedy_resident_budget_mb", None)
    if budget is None:
        budget = getattr(getattr(adapter, "runner", None), "memory_limit_mb", None)
    need = all_parts_memory_mb([Path(index).stat().st_size for index in parts.values()], Path(nodes).stat().st_size)
    return budget is None or need <= budget


# Greedy by levels in groups. The passes keep every request of their chunks until
# the final replay, and on a real database that is the bulk of the job: with 2x250
# metagenome reads on the medium database (275,000 real nr proteins, 3 parts) the job's
# own files peaked at ~75 KB per pair, 64 KB of it requests — 1B, 2B and 3B alone 56 KB,
# the up to 19 substitution variants of every candidate seed. (On the tiny database, where
# few seeds match, the same reads needed 6.5 KB: an estimate made there is
# far too low.) So a job is searched in groups of chunks: each group is prepared, searched
# level by level over every part, replayed and published before the next one begins, and
# the files of its passes are deleted in between — the next group writes into the same
# blocks of the Linux disk (inside WSL ext4.vhdx does not grow on such a rewrite:
# measured). A group is as large as the disk can hold. The results do not depend on the
# grouping: every chunk is still searched in every part, and nothing in the passes crosses
# chunks (floors, thresholds and listings belong to one object or chunk). More groups only
# cost time: each loads every part once per pass.
#
# Until a group of this job has been measured, an object is taken to cost
# LEVELS_PRIOR_RATIO bytes per byte of its canonical FASTA: 139 on the medium database,
# doubled because nr_euk is a thousand times larger and more of its random seeds reach the
# thresholds. Each finished group measures its own cost (the free space before it less the
# least seen while it ran); the largest so far, times LEVELS_COST_MARGIN, sizes the next
# groups and is kept in greedy-levels-cost.json for a resume. After a group the disk guard had to
# stop, no group is more than half as large ("at_most" there), but for MIN_GROUP_OBJECTS: smaller ones
# would load the parts so often that the disk had better be freed. A group whose search was done keeps
# its passes all the same, once (`searched`). The cost is not doubled
# instead, against the room a read had been given: with few reads left in much room that would be
# megabytes a read, and the resumed job would ask for more disk than there is, for good.
# The first group is sized by LEVELS_FIRST_RATIO, what a read is expected to take, not by twice
# the prior: with the prior the first group of the job on nr_euk 2026 was 525,568 of 11,730,185 pairs,
# and every part was loaded again for every pass of the rest, which all of them together would have
# fitted (8,216 bytes a pair, 18.5 a byte of FASTA; 24-36 on the medium database with compact B rows). A group
# that turns out larger than the disk is cut to its first chunks before a pass, and keeps its finished
# passes (runtime/levels_room.py). The prior still decides whether a job may start at all (levels_need).
# Greedy by levels names every stage of the search before it begins (greedy_levels.stages: A, then B and T
# per mismatch), and so does mpgreedy's planner; a profile may ask for any number of mismatches up to Kaiju's
# own limit, and the names of a thousand million stages would take the memory of the job before a read is
# searched. Above this the job is refused and can be searched by the lockstep Greedy (METAPOOL_GREEDY_LEVELS=0).
LEVELS_MAX_MISMATCHES = 16
LEVELS_PRIOR_RATIO = 280
LEVELS_FIRST_RATIO = 20
LEVELS_COST_MARGIN = 1.25
PUBLISHED_PER_OBJECT = 512        # what a published chunk keeps per object (~370 B measured)
# The results of a read pair: the final tables and the report's SQLite, TSV and CSV (original
# headers in each), both Greedy sidecars, and for a batch the tables and the report again per
# sample plus the Kaiju files. Measured (real 2x250 MiSeq pairs, ~110 bytes of headers per
# pair, a batch of four): 2.1 KB with 6 % of the pairs classified, 3.9 KB had every pair been
# classified with the deep lineage of Apis mellifera — the lineage is repeated in the TSV, the
# CSV and kaiju.names.out. With less (1,024 bytes, say) a job would start whose results could
# not then be written. A reserve for that scenario, not a bound: longer headers
# (600 bytes a mate would take ~7 KB a pair) or many deep taxa write more, and then the disk
# guard stops the job while it writes its results — resumable, its published chunks are kept.
# A single sample writes about half of this.
RESULTS_PER_OBJECT = 4096
MIN_GROUP_OBJECTS = 100_000       # with less room per group the part loads would never end: refuse
LEVELS_PLAN = "greedy-levels-group.json"  # the open group: {"first", "take"}
LEVELS_GROUP_PROGRESS = ("Greedy by levels: from read {first} of {total}, in groups of up to {count} reads (about "
                         "{groups} to go); a group needs about {need} GiB of disk, {free} GiB can be written{where}")
LEVELS_GROUP_REFUSAL = ("Greedy by levels needs about {need} GiB of disk to search even {count} reads at a time, and "
                        "only {free} GiB can be written{where}; this counts the {floor} GiB MetaPool keeps free and "
                        "the room for the results. Free space, or run fewer samples in one analysis.")
# the room planned for the groups counts the blocks the Linux disk's file already
# holds, which only Linux can write again; the window's copies of the results (its cache, and the
# folder a turn of an analysis in turns is saved to) need the drive's own free space, so that is
# checked as the drive shows it, before every group.
LEVELS_CUT_PROGRESS = ("Greedy by levels: this group would still write about {need} GiB, and {free} GiB can be "
                       "written: it goes on with its first {count} reads, the other {left} open the next group")
COPY_ROOM_REFUSAL = ("The window's copies of the results of this analysis need up to {size} GiB on drive {drive}, "
                     "which has {free} GiB free; MetaPool keeps {floor} GiB free there, and space freed inside "
                     "Linux does not reach that drive. Free space on that drive, then resume the analysis.")


def levels_need(remaining: int, objects: int, cost: float) -> int:
    """What a levels job needs above the floor to finish from a group of `remaining` of its
    `objects`: the chunks still to publish and the results of every object; and its last
    group, after all the others are published, at `cost` bytes a read. One rule for the job
    (_LevelGroups.begin) and for the plan of an analysis in turns (runtime/turns.py)."""
    wanted = min(remaining, MIN_GROUP_OBJECTS)
    end = remaining * PUBLISHED_PER_OBJECT + objects * RESULTS_PER_OBJECT
    # a group ends on a whole chunk, but never past the last read
    last = (remaining - wanted) * PUBLISHED_PER_OBJECT + min(remaining, wanted + CHUNK_OBJECTS) * cost
    return math.ceil(max(end, last))


def _drop_levels(work: Path) -> None:
    """Removes a levels job's pass folder: its passes serve only a resume of their own group."""
    folder = Path(work) / "greedy-levels"
    if folder.is_symlink():
        raise JobError("Greedy levels workspace is a symlink")
    if folder.exists():
        shutil.rmtree(folder)


def _tree_bytes(folder: Path) -> int:
    total = 0
    if folder.is_dir() and not folder.is_symlink():
        for path in folder.rglob("*"):
            try:
                if path.is_file() and not path.is_symlink():
                    total += path.stat().st_size
            except OSError:
                continue
    return total


class _FreeSampler:
    """The least free space of the Linux file system seen while a group runs."""

    def __init__(self, path: Path, held: int = 0, every: float = 0.25):
        # `held`: bytes of this group already on disk when it starts (the passes of a
        # stopped attempt), part of what it costs whether they are kept or replaced
        self.path, self.every, self.held = Path(path), every, held
        self.start_free = self.least = shutil.disk_usage(self.path).free
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._watch, name="metapool-levels-group", daemon=True)
        self._thread.start()

    def _watch(self) -> None:
        while not self._done.wait(self.every):
            try:
                self.least = min(self.least, shutil.disk_usage(self.path).free)
            except OSError:
                continue

    def close(self) -> int:
        """Bytes the group took at its fullest."""
        self._done.set()
        self._thread.join(timeout=5)
        try:
            self.least = min(self.least, shutil.disk_usage(self.path).free)
        except OSError:
            pass
        return max(0, self.start_free + self.held - self.least)


class _LevelGroups:
    """Sizes the groups of a levels job and measures what each one costs."""

    def __init__(self, controller, run_id, work: Path, objects: int, canonical: int):
        self.controller, self.run_id, self.work, self.objects = controller, run_id, Path(work), objects
        self.per_byte = canonical / objects if objects and canonical else 0.0
        self.cost_file = self.work / "greedy-levels-cost.json"
        self.plan_file = self.work / LEVELS_PLAN
        self.measured = self.at_most = None     # bytes a read; reads a group (after one the disk stopped)
        try:
            kept = json.loads(self.cost_file.read_text(encoding="utf-8"))
            self.at_most = int(kept["at_most"]) if kept.get("at_most") else None
            self.measured = float(kept["bytes_per_object"]) if kept["bytes_per_object"] else None
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        self._sampler = None
        self._first = 1        # the first object of the open group
        self._take = 0         # the size planned for the open group
        self._objects = 0      # the objects the group that runs has (fewer once it is cut)
        self._peak = 0.0       # what a read had cost at its fullest when the open group was cut
        self._searched = self._spared = False  # see `searched`
        try:
            # a turn of an analysis in turns names the drive its results are saved to,
            # in its manifest — kept for a resume too; the plan counted that copy, so the job does
            self.output_drive = controller.store.manifest(run_id).get("output_drive")
        except (AttributeError, JobError, OSError, ValueError):
            self.output_drive = None

    def _window_copy(self, space) -> int:
        """Bytes to keep on the drive for the window's copies of the results: RESULTS_PER_OBJECT
        per object for each copy written to the drive of the Linux disk — the window's own (its
        result cache) and, for a turn of an analysis in turns, the one saved to the chosen folder;
        0 with no window, another drive, or the disk's drive unknown (then only Linux's own room
        is known anyway). The export refuses a copy the drive cannot hold
        (wsl_worker.export_results), and so does the save (gui/turn_runner.py)."""
        delivery = getattr(self.controller, "delivery", None)
        if space.drive is None or space.windows is None:
            return 0
        copies = int(delivery is not None and volume_of(delivery) == space.drive)
        copies += int(self.output_drive == space.drive)
        return copies * self.objects * RESULTS_PER_OBJECT

    def cost(self) -> float:
        """Bytes one object takes while its group runs."""
        if self.measured is not None:
            return max(self.measured * LEVELS_COST_MARGIN, 1.0)
        return max(self.per_byte * LEVELS_PRIOR_RATIO, 1.0)

    def expected(self) -> float:
        """Bytes one object is expected to take, to size a group by: the measured cost with its margin,
        or before any group has run the first ratio, a middle figure: a group too large for the disk is cut."""
        return self.cost() if self.measured is not None else max(self.per_byte * LEVELS_FIRST_RATIO, 1.0)

    def room_left(self) -> int:
        """Bytes the open group can still write above the floor and the window's copies."""
        space = planning_room(self.work)
        copy = self._window_copy(space)
        return (min(space.linux, space.windows - copy) if copy else space.free) - DISK_FLOOR

    def begin(self, first: int, prepared=()) -> int:
        """Objects the group that starts at object `first` may take; refuses when not even
        MIN_GROUP_OBJECTS of them fit. Starts measuring the group. `prepared`: (objects, bytes) of the
        chunks a cut group left prepared: on disk already. Each goes with the group that takes it,
        so what this group takes of them is part of its cost, and none is there when the job ends."""
        def ready(reads: int) -> int:
            """Bytes of the prepared chunks that a group of `reads` objects takes."""
            taken = size = 0
            for count, held_bytes in prepared:
                if taken >= reads:
                    break
                taken, size = taken + count, size + held_bytes
            return size
        remaining = self.objects - first + 1
        try:
            plan = json.loads(self.plan_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            plan = None
        forced = os.environ.get("METAPOOL_GREEDY_LEVELS_GROUP", "").strip()  # checks: groups of a given size
        if forced and not forced.isdigit():
            raise JobError("METAPOOL_GREEDY_LEVELS_GROUP must be a number of reads")
        # after a group the disk stopped, none is larger than this
        wanted = min(remaining, MIN_GROUP_OBJECTS)
        largest = remaining if self.at_most is None else min(remaining, max(wanted, self.at_most))
        # the same group as before only at the same size: a forced size (checks) other than the
        # plan's makes another group, whose passes are of no use
        resuming = (isinstance(plan, dict) and plan.get("first") == first and isinstance(plan.get("take"), int)
                    and (not forced or min(remaining, max(1, int(forced))) == plan["take"])
                    # a larger plan is of the group the disk stopped: killed before it was deleted (`_failed`)
                    and (bool(forced) or plan["take"] <= largest))
        # A cut writes its plan first and the folder's identity last. Stopped in between, the folder holds the
        # passes of the larger group: of no use to this one, and measured as if they were they could make a read look
        # so dear that the job is refused.
        between = False
        if resuming and "chunks" in plan:
            try:
                identity = json.loads((self.work / "greedy-levels" / "identity.json").read_text(encoding="utf-8"))
                between = len(identity["chunks"]) != plan["chunks"]
            except (OSError, ValueError, KeyError, TypeError):
                between = True
        if not resuming or between:
            # Passes left by another group (one the disk guard stopped, so planned smaller now,
            # or one that was partly published) can never serve this one. They go before the
            # room is measured: deleted only when this group's chunks were prepared, they and
            # the new inputs would have shared a room counted once.
            _drop_levels(self.work)
        space = planning_room(self.work)
        # the passes of this same group, stopped, are kept or replaced, so their room counts
        held = _tree_bytes(self.work / "greedy-levels")
        shown = space.free + held
        # when the job is done the window copies its results to its own folder
        # (wsl_client.execute, export_results). On the drive that holds the Linux disk that copy
        # needs the drive's own free space: ext4.vhdx keeps every block the groups' passes made
        # it take, and only Linux can write those again. So the copy is taken off the drive's
        # side before any of the room is planned, for the groups as for the end of the job.
        copy = self._window_copy(space)
        free = (min(space.linux, space.windows - copy) + held) if copy else shown
        if copy:
            # the blocks the Linux disk holds serve Linux only; the copy needs the
            # drive's own free space — and that only shrinks while the job runs, as the disk grows
            strict = room(self.work)
            if strict.windows is not None and strict.windows - copy < DISK_FLOOR:
                raise JobError(COPY_ROOM_REFUSAL.format(size=gib(copy), drive=shown_drive(space.drive, self.work),
                                                        free=gib(strict.windows),
                                                        floor=gib(DISK_FLOOR)))
        cost = self.cost()
        # the chunks later groups publish and the results do not coexist with
        # this group's passes — they are deleted before the next group begins, and the results
        # are written after the last group — so a group may take all the room above the floor,
        # less one chunk (a group ends on a whole chunk, up to CHUNK_OBJECTS - 1 reads past its
        # size). What the job needs
        # to finish is checked on its own (levels_need): the chunks still to publish and the
        # results of every read; and its last group, after all the others are published.
        need = levels_need(remaining, self.objects, cost)
        # The first group is sized by what a read is expected to take (`expected`), not at twice the prior,
        # and cut where it stands if it takes more (fit).
        # When that room holds fewer than `wanted` reads, the group is `wanted` reads all the same —
        # `need` has made sure they fit at the prior.
        per_read = self.expected()
        budget, whole = free - DISK_FLOOR, 0
        fits = int(max(0, budget) // per_read) - CHUNK_OBJECTS
        for count, held_bytes in prepared:  # each chunk the group takes brings its own inputs
            whole, budget = whole + count, budget + held_bytes
            if budget // per_read >= whole:
                fits = max(fits, whole, int(budget // per_read) - CHUNK_OBJECTS)
        if not forced and free + ready(remaining) - DISK_FLOOR < need:
            # also on a resume: the group kept is resumed as it was sealed, but only
            # when the job can still finish. Shown as the drive shows it: what was kept for the
            # window's copy is part of the need.
            raise JobError(LEVELS_GROUP_REFUSAL.format(
                need=gib(need + DISK_FLOOR + shown - free), count=wanted, free=gib(shown), where=space.where(),
                floor=gib(DISK_FLOOR)))
        if forced:
            take = min(remaining, max(1, int(forced)))
        elif resuming:
            # a resume: the same group as before, so the passes it kept match their seal
            take = min(remaining, max(1, plan["take"]))
        else:
            take = min(largest, max(wanted, fits))
        self._searched, self._spared = False, resuming and plan.get("spared") is True
        atomic_json(self.plan_file, {"first": first, "take": take, **({"spared": True} if self._spared else {})})
        self.controller._emit(self.run_id, RunState.RUNNING, 0, LEVELS_GROUP_PROGRESS.format(
            first=first, total=self.objects, count=take, groups=math.ceil(remaining / take),
            need=gib(take * per_read), free=gib(shown), where=space.where()))
        self._sampler = _FreeSampler(self.work, held + ready(take))
        self._first, self._take, self._peak = first, take, 0.0
        return take

    def run(self, search, objects: int) -> int:
        """Runs the group (`search`), then keeps what it cost per object."""
        self._objects = objects
        try:
            classified = search()
        except BaseException as error:
            sampler, self._sampler = self._sampler, None
            self._failed(sampler, self._objects, error)
            raise
        sampler, self._sampler = self._sampler, None
        used = sampler.close() if sampler is not None else 0
        self._remember(max(self._peak, used / max(self._objects, 1)))
        self.plan_file.unlink(missing_ok=True)
        return classified

    def fit(self, name: str, weights: list[int], objects: list[int], held: int, coming: float) -> int:
        """How many of the group's first chunks go on into pass `name`: all of them while the disk can
        hold the `coming` bytes the group will still write (levels_room.to_come); `held`: the bytes of the
        passes so far, which a cut frees in part. METAPOOL_GREEDY_LEVELS_CUT=<pass>:<reads> forces a cut
        before that pass (checks)."""
        forced = os.environ.get("METAPOOL_GREEDY_LEVELS_CUT", "").strip()
        if forced:
            stage, _, reads = forced.partition(":")
            if not reads.isdigit():
                raise JobError("METAPOOL_GREEDY_LEVELS_CUT must be a pass and a number of reads, as 2B:1000")
            if stage != name:
                return len(objects)
            return chunks_that_fit(weights, objects, 0, 0, 1.0, max(1, int(reads)))
        return chunks_that_fit(weights, objects, self.room_left(), held, coming, MIN_GROUP_OBJECTS)

    def cut(self, objects: int, chunks: int, coming: float) -> None:
        """The group is to go on with its first `objects` objects, `chunks` chunks. Said and planned before
        anything is cut: from here on a resume prepares the smaller group. The group counts as the whole one until
        its passes are cut (`recount`): stopped before that, what it took belongs to all its reads."""
        self.controller._emit(self.run_id, RunState.RUNNING, 0, LEVELS_CUT_PROGRESS.format(
            need=gib(coming), free=gib(max(0, self.room_left() + DISK_FLOOR)), count=objects,
            left=self._objects - objects))
        atomic_json(self.plan_file, {"first": self._first, "take": objects, "chunks": chunks})

    def recount(self, held: int, objects: int | None = None) -> None:
        """Measures the group from here on: `held` bytes of it are on disk. After a cut the group is its first
        `objects` objects, and what the chunks left out took of the passes would otherwise weigh on them. The same
        when the passes found on disk were another group's and are gone. What the group took before a cut is kept
        as a cost of each of the reads it had: the next group writes those passes whole again."""
        used = self._sampler.close() if self._sampler is not None else 0
        if objects is not None:
            self._peak = max(self._peak, used / max(self._objects, 1))
            self._take = self._objects = objects
        self._sampler = _FreeSampler(self.work, held)

    def searched(self) -> None:
        """The passes of the group and its last replay are done; what is left is to save its answers. That makes
        more room than it takes, so a disk that fills now was filled by something else: the passes stay for the resume,
        as after a Stop. Once ("spared" in the plan): stopped here again, the group is planned smaller as any other."""
        self._searched = True

    def abandon(self, error: BaseException) -> None:
        """The job stopped while a group's chunks were being prepared. What the group took
        is measured against the size planned for it: against the reads prepared so far,
        the passes kept from an earlier attempt would weigh on a few reads, and a stop
        before the first one divided everything by one read and asked for hundreds of TiB
        on resume."""
        sampler, self._sampler = self._sampler, None
        if sampler is not None:
            self._failed(sampler, self._take, error)

    def _failed(self, sampler, objects: int, error: BaseException) -> None:
        used = sampler.close() if sampler is not None else 0
        guard = getattr(self.controller, "_disk_guard", None)
        # the guard stopped the job, the check before a chunk refused (jobs.low_space_error),
        # or a write found the disk full
        if (getattr(guard, "low", None) is not None or getattr(error, "low_space", None) is not None
                or isinstance(error, OSError) and error.errno == errno.ENOSPC):
            if self._searched and not self._spared:
                try:
                    atomic_json(self.plan_file, dict(json.loads(self.plan_file.read_text(encoding="utf-8")), spared=True))
                except (OSError, ValueError):
                    pass  # too full even for that: spared once more, when there is room again
                return
            # the disk could not hold this group: the next attempt plans one half as large
            # (and so is a new group, whose passes start afresh).
            # Half the reads it was planned with, whatever filled the disk. What a read costs is
            # raised only by what these reads took, and never lowered by a group that did not end.
            # (What filled the disk may have been another program: then this job keeps planning groups
            # smaller than the disk would hold, until the file is deleted. backlog item 42.)
            # Told before the plan goes: stopped in between, the resume finds a plan larger than it may
            # be and plans anew (`begin`). A full disk may refuse the estimate; the plan goes all
            # the same — a delete needs no room, and the resume must not bring this group back. Neither may hide the error that stopped the job.
            self.at_most = max(1, (self._take or objects) // 2)
            per_object = used / objects if objects > 0 else 0.0
            try:
                self._remember(per_object if per_object * LEVELS_COST_MARGIN > self.cost() else 0.0)
            except OSError:
                pass  # kept for this attempt only
            try:
                self.plan_file.unlink(missing_ok=True)
            except OSError:
                pass

    def _remember(self, per_object: float) -> None:
        self.measured = max(self.measured or 0.0, per_object) or None
        atomic_json(self.cost_file, {"bytes_per_object": self.measured,
                                     **({"at_most": self.at_most} if self.at_most is not None else {})})


def _canonical_bytes(prepared) -> int:
    total = 0
    for key in ("reads1", "reads2"):
        entry = prepared["files"].get(key)
        if entry:
            try:
                total += Path(entry["path"]).stat().st_size
            except OSError:
                return 0
    return total


# the chunks of Greedy by levels are prepared, and at the end sealed, several at once in helper processes
# (runtime/helpers.py). For each its reads are read, Kaiju's preparation and mpgreedy prepare run, the pinned files
# around them looked at and later its answers checked: ~190 ms a chunk in one thread while the other processors
# wait, 2.4 hours for the 45,800 chunks of one large analysis. Each chunk is made from its own reads alone, so the
# bytes are the same as by one thread, and the groups are filled in order.
CHUNKS_AT_ONCE = 16
CHUNK_HELPER_MB = 96      # memory of a helper and the program it runs, at most: measured 54 MiB for Kaiju's -P on the
#                           largest chunk, a pair of 1 MB reads (24 on 256 pairs of 2x250), 23 for mpgreedy prepare
#                           after it, and 30 for the Python
SHOW_SECONDS = 1.0        # what the chunks do is shown, and the disk asked for its room, at most this often


class ChunkWork:
    """What is done to one chunk by itself, whatever the others do: its preparation before the search and its seal
    after it. The same in the job's own process (`here`) and in a helper (`chunk_helper`)."""

    def __init__(self, adapter, database, reference, *, parts: dict, profile: KaijuProfile, run: Path | None = None,
                 kaiju_threads: int | None = None, preparation: tuple | None = None, tool: Path | None = None,
                 shared: bool = False, paired: bool = False, use_levels: bool = True):
        """parts: {part ID: its index}. The rest is for `prepare`; preparation: (index, nodes) of _preparation_inputs;
        tool: the mpgreedy that writes a chunk's input, None when this runtime's cannot."""
        self.adapter, self.database, self.reference, self.parts = adapter, database, reference, parts
        self.profile, self.run, self.preparation, self.tool = profile, run, preparation, tool
        self.kaiju_profile = profile if kaiju_threads is None else replace(profile, threads=kaiju_threads)
        self.shared, self.paired, self.use_levels = shared, paired, use_levels

    def prepare(self, first: int, last: int, temporary: Path, check) -> tuple[NativeInput | None, str | None]:
        """The chunk's reads through Kaiju's preparation, and its input for mpgreedy written by mpgreedy itself:
        (the input, None), or (None, why mpgreedy refused it, if it was asked): the Python reads the preparation then."""
        self.adapter.run_greedy_preparation(
            index=self.preparation[0], nodes=self.preparation[1], reads=temporary / "reads1.fna",
            reads2=temporary / "reads2.fna" if self.paired else None,
            output=temporary / "preparation.tsv", profile=self.kaiju_profile,
            log_prefix=self.run / "logs" / f"greedy-{first:012d}-prepare")
        if self.tool is None:
            return None, None
        try:
            native_input = native_prepare(
                self.tool, self.adapter.runner, temporary / "preparation.tsv", first, last - first + 1,
                temporary / ("levels-input.tsv" if self.use_levels else "native-input.tsv"), self.profile,
                self.reference, shared_tables=self.shared, check=check)
        except NativePrepareRefused as refusal:
            return None, str(refusal)
        if self.use_levels:
            # the passes read only levels-input.tsv, and the final replay now reads that same pinned file rather
            # than writing it again from the SQLite, so what it was made from goes now, not at publication. A resume
            # prepares every unpublished chunk again from scratch: nothing removed here is ever wanted back.
            _drop_preparation(temporary)
        return native_input, None

    def seal(self, first: int, last: int, temporary: Path, identity: dict, summary, check) -> int:
        """A finished chunk checked, written through to the disk and given its checkpoint: all of its publication but
        the name. Returns the reads classified."""
        count = _validate_artifacts(temporary, first, last, self.parts, check, replay_protocol(self.adapter))
        if (summary.objects != last - first + 1 or summary.classified != count
                or summary.parts != len(self.parts)):
            raise JobError("Greedy finished chunk summary/coverage disagrees")
        check()
        self.adapter.engine.verify()
        self.database.verify(self.adapter.engine, check=check)
        # the preparation goes before the inventory is taken, so what the checkpoint
        # pins is what the chunk will still hold.
        dropped = _drop_intermediates(temporary, check)
        checkpoint = dict(identity, classified=count, search=asdict(summary),
                          files=_inventory(temporary, check), dropped=dropped, completed_at=utc_now())
        fsync_paths(path for path in temporary.rglob("*") if path.is_file())
        atomic_json(temporary / "checkpoint.json", checkpoint)
        return count

    def here(self, kind: str, *task):
        return getattr(self, kind)(*task)


@dataclass(frozen=True)
class ChunkJob:
    """What a helper must know of a job to do its ChunkWork: the pins themselves, not where to look for them."""
    project_root: str
    run_id: str
    engines: str
    build_id: str
    engine_manifest: str
    inspected: dict       # what the job's adapter has read from the engine's own programs
    database: DatabasePin
    reference: tuple      # the fields of the PackedReference
    memory_mb: int | None
    at_once: int
    work: dict            # ChunkWork's options


def chunk_helper(context, job: ChunkJob):
    """The setup of a helper (helpers.Setup): the job's engine pinned again, and programs of its own started and
    journalled as the job does, within this helper's share of the memory limit."""
    from .jobs import _LoggedRunner
    engine = EngineRegistry(job.engines).pin(job.build_id)
    if engine.manifest_hash != job.engine_manifest:
        raise JobError("The pinned engine build changed")
    adapter = KaijuAdapter(engine, _LoggedRunner(RunStore(job.project_root), job.run_id, at_once=job.at_once,
                                                 cancel_event=context.cancel_event, memory_limit_mb=job.memory_mb))
    adapter._inspected.update(job.inspected)
    return ChunkWork(adapter, job.database, PackedReference(*job.reference), **job.work).here


def chunk_workers(controller, run_id, run, work, spec, database, reference, adapter, options: dict, chunks: int,
                  check) -> helpers.Here | helpers.Helpers:
    """The processes that work on about `chunks` chunks: `submit(kind, ...)` is ChunkWork's method of that name.
    options: ChunkWork's own. Helpers only for a real job, and only when the digests of the pinned files are known (all
    but what is read in a moment): each helper would read a database of hundreds of GB again for itself."""
    budget, count = getattr(spec, "memory_budget_mb", None), 1
    if (getattr(controller, "adapter_factory", None) is KaijuAdapter and type(adapter) is KaijuAdapter
            and isinstance(adapter.engine, EnginePin) and isinstance(database, DatabasePin)
            and isinstance(reference, PackedReference)):
        count = helpers.how_many(chunks, spec.profile.threads, most=CHUNKS_AT_ONCE, budget_mb=budget,
                                 task_mb=CHUNK_HELPER_MB)
    if count > 1:
        # all of them looked at once more here: what changed is found before any helper is started
        adapter.engine.verify()
        reference.verify(check)
        database.verify(adapter.engine, check=check)
        known, unread = known_digests({*adapter.engine.files(), *reference.files(), *database.files()})
        if unread < STORE_MIN_BYTES:
            engine = adapter.engine
            job = ChunkJob(
                project_root=str(controller.store.project_root), run_id=run_id, engines=str(engine.root.parent),
                build_id=engine.build_id, engine_manifest=engine.manifest_hash, inspected=dict(adapter._inspected),
                database=database, reference=(reference.path, reference.sha256, reference.parts, reference.records,
                                              reference.limits),
                memory_mb=None if budget is None else max(1, budget // count), at_once=count,
                work=dict(options, kaiju_threads=max(1, spec.profile.threads // count)))
            return helpers.start(count, helpers.Setup(__name__, "chunk_helper", (job,), known),
                                 ChunkWork(adapter, database, reference, **options).here, folder=work,
                                 log=Path(run) / "logs" / "helpers.stderr.log", check=check)
    return helpers.Here(ChunkWork(adapter, database, reference, **options).here, check)


def run_chunks(controller, run_id, run, work, manifest, spec, database, reference, adapter, prepared):
    root = work / "greedy-chunks"
    if root.is_symlink() or root.resolve().parent != work.resolve():
        raise JobError("Greedy chunk workspace escapes its analysis directory")
    root.mkdir(exist_ok=True)
    parts = {part.part_id: part.index for part in database.parts}
    manifest_sha = sha256_file(run / "manifest.json")
    objects = prepared["objects"]
    check = controller._check_cancelled
    classified = 0
    second = None
    # The native coordinator (one mpgreedy session for the whole job, every part
    # loaded once) when this runtime pinned it and every part fits the budget.
    package = getattr(controller, "greedy_native", None)
    use_native = package is not None and native_supported(adapter) and _native_fits(adapter, parts, database.taxonomy)
    # when every part does not fit the limit, Greedy by levels (each part
    # loaded once per pass) instead of lockstep requests. METAPOOL_GREEDY_LEVELS=1
    # forces it (checks), =0 disables it.
    forced = os.environ.get("METAPOOL_GREEDY_LEVELS")
    from metapool.results.greedy_levels import levels_supported, tables_shared
    shared = tables_shared(package)  # the pinned mpgreedy reads score sets
    use_levels = (levels_supported(package) and native_supported(adapter) and forced != "0"
                  and (forced == "1" or not use_native))
    if use_levels and spec.profile.mismatches > LEVELS_MAX_MISMATCHES:
        raise JobError(f"Greedy by levels searches up to {LEVELS_MAX_MISMATCHES} mismatches, and this job asks for "
                       f"{spec.profile.mismatches}: every stage of the search is named before it begins. Ask for "
                       "fewer mismatches.")
    groups = workers = None
    letters = _canonical_bytes(prepared)
    if use_levels:
        use_native = False
        groups = _LevelGroups(controller, run_id, work, objects, letters)
        # every unpublished chunk is prepared again when its group comes (as before);
        # those of a stopped attempt go now, so that their room counts for the first group
        for stale in sorted(root.iterdir()):
            if stale.is_dir() and re.fullmatch(r"[0-9]{12}\.partial", stale.name):
                _remove_partial(stale, root)
    else:
        # the passes and the plan of a levels attempt of this job (resumed now by another
        # method: more memory, or levels switched off) serve no other method; they go before
        # this one needs the room
        _drop_levels(work)
        (work / LEVELS_PLAN).unlink(missing_ok=True)
    # the chunk inputs of mpgreedy written by mpgreedy itself from Kaiju's preparation (no SQLite);
    # a preparation it refuses is read by prepare_greedy as before
    native_prepare_tool = None
    if (use_levels or use_native) and prepare_supported(package):
        package.verify()
        native_prepare_tool = package.root / "bin/mpgreedy"
    options = dict(parts=parts, profile=spec.profile, run=run, tool=native_prepare_tool, shared=shared,
                   paired=spec.input2 is not None, use_levels=use_levels)
    todo = []  # levels mode: prepared chunks waiting for the passes, the current group's first
    preparing = []  # those of the group still being prepared, after todo's: (what todo holds of each, its future)
    take = waiting = 0  # objects the current group may take; objects in todo and preparing
    shown = looked = None

    def show(message: str, *, last: bool = False) -> None:
        """What the chunks do, at most once in SHOW_SECONDS: each message writes the state through to the disk."""
        nonlocal shown
        if last or shown is None or time.monotonic() - shown >= SHOW_SECONDS:
            controller._emit(run_id, RunState.RUNNING, 0, message)
            shown = time.monotonic()

    def look_at_disk() -> None:
        """Room for the next chunk; asked at most once in SHOW_SECONDS (inside WSL it is the Windows drive's too, 2-3
        ms): a chunk writes less than 10 MB, and the disk guard watches the whole run."""
        nonlocal looked
        if looked is None or time.monotonic() - looked >= SHOW_SECONDS:
            controller._disk_check(work)
            looked = time.monotonic()

    def chunks_of(reads: int) -> int:
        """About how many chunks so many of the reads make."""
        return math.ceil(max(reads / CHUNK_OBJECTS, letters * reads / max(1, objects) / CHUNK_SEQUENCE_BYTES))

    def read_by_python(first, last, temporary, refused):
        """The chunk's preparation read by the Python: mpgreedy refused it, or cannot do it."""
        if refused is not None:
            _note_prepare_refusal(run, first, last, refused)
        return prepare_greedy(temporary / "preparation.tsv", (f"mp{ordinal:012d}" for ordinal in range(first, last + 1)),
                              temporary / "prepared.sqlite", spec.profile, reference, check_cancelled=check)

    def prepared_chunk() -> None:
        """The first of the chunks being prepared, which is ready, goes to todo with its input."""
        (first, last, temporary, identity), future = preparing.pop(0)
        native_input, refused = future.result()
        if native_input is None:
            chunk = read_by_python(first, last, temporary, refused)
            native_input = NativeCoordinator.write_input(chunk, temporary / "levels-input.tsv", reference, check,
                                                         shared_tables=shared)
            _drop_preparation(temporary)  # as ChunkWork.prepare
        todo.append((first, last, temporary, identity, native_input))

    def all_prepared() -> None:
        """Every chunk of the group is prepared, and nothing but the passes is to run now."""
        nonlocal workers
        if workers is not None:
            workers.wait()
            while preparing:
                prepared_chunk()
            workers.close()
            workers = None

    def search_groups(at_end: bool) -> int:
        """Searches the prepared chunks once they fill the group (or no more come); returns the reads
        classified. A group that was cut leaves its last chunks here: they open the next one."""
        nonlocal take, waiting
        found = 0
        all_prepared()
        while todo and (at_end or waiting >= take):
            count = reads = 0
            while count < len(todo) and reads < take:
                reads += todo[count][1] - todo[count][0] + 1
                count += 1
            classified, searched = _run_group(controller, run_id, run, work, spec, database, reference, adapter,
                                              package, parts, todo[:count], check, groups)
            found += classified
            waiting -= sum(last - first + 1 for first, last, *_ in todo[:searched])
            del todo[:searched]
            if todo:
                take = groups.begin(todo[0][0], [(last - first + 1, _tree_bytes(folder))
                                                 for first, last, folder, *_ in todo])
        return found
    native = None
    firsts = []
    try:
        with Path(prepared["files"]["reads1"]["path"]).open("rb") as first_input:
            if spec.input2 is not None:
                second = Path(prepared["files"]["reads2"]["path"]).open("rb")
            pending, following = None, 1
            while following <= objects:
                # Records of the next chunk: up to CHUNK_OBJECTS objects and
                # CHUNK_SEQUENCE_BYTES bytes (at least one object).
                first, batch, chunk_bytes = following, [], 0
                while following <= objects and len(batch) < CHUNK_OBJECTS:
                    if pending is None:
                        object_id = f"mp{following:012d}"
                        records = [_record(first_input, object_id, check)]
                        if second is not None:
                            records.append(_record(second, object_id, check))
                    else:
                        records, pending = pending, None
                    size = sum(map(len, records))
                    if batch and chunk_bytes + size > CHUNK_SEQUENCE_BYTES:
                        pending = records  # opens the next chunk
                        break
                    batch.append(records)
                    chunk_bytes += size
                    following += 1
                if chunk_bytes > MAX_CHUNK_BYTES:
                    raise JobError("Greedy input chunk exceeds its supported bound; no reads were dropped")
                last = first + len(batch) - 1
                firsts.append(first)
                ready = root / f"{first:012d}"
                temporary = root / f"{first:012d}.partial"
                identity = {"schema_version": 1, "protocol": JOB_PROTOCOL,
                            "manifest_sha256": manifest_sha, "first": first, "last": last,
                            "parts": list(parts), "objects": last - first + 1}
                prior = None
                if ready.exists():
                    if ready.is_symlink():
                        raise JobError("Greedy checkpoint directory is a symlink")
                    prior = json.loads((ready / "checkpoint.json").read_text(encoding="utf-8"))
                    if any(prior.get(key) != value for key, value in identity.items()):
                        raise JobError("Greedy chunk checkpoint belongs to another configuration")
                    if _inventory(ready, check) != prior.get("files"):
                        raise JobError("Greedy completed chunk changed or is incomplete")
                    count = _validate_artifacts(ready, first, last, parts, check, replay_protocol(adapter))
                    if count != prior.get("classified"):
                        raise JobError("Greedy checkpoint classified count changed")
                    classified += count
                else:
                    look_at_disk()
                    if use_levels and not (todo or preparing):
                        take = groups.begin(first)  # a new group, as large as the disk holds
                    _remove_partial(temporary, root)
                    temporary.mkdir()
                outputs = []
                try:
                    if prior is None:
                        outputs = [(temporary / "reads1.fna").open("xb")]
                        if second is not None:
                            outputs.append((temporary / "reads2.fna").open("xb"))
                    for records in batch:
                        for output, record in zip(outputs, records):
                            output.write(record)
                finally:
                    for output in outputs:
                        output.close()
                if prior is None:
                    show(f"Greedy: objects {first}–{last} of {objects}; querying all parts")
                    if "preparation" not in options:
                        options["preparation"] = _preparation_inputs(controller, adapter, parts, database)
                    if use_levels:
                        if workers is None:  # a new group, or what a cut left of one
                            workers = chunk_workers(controller, run_id, run, work, spec, database, reference, adapter,
                                                    options, chunks_of(min(take - waiting, objects - first + 1)), check)
                        preparing.append(((first, last, temporary, identity),
                                          workers.submit("prepare", first, last, temporary)))
                        while preparing and preparing[0][1].done():
                            prepared_chunk()
                        waiting += last - first + 1
                        if waiting >= take:
                            classified += search_groups(False)
                        continue
                    chunk, (native_input, refused) = None, ChunkWork(adapter, database, reference, **options).prepare(
                        first, last, temporary, check)
                    if native_input is None:
                        chunk = read_by_python(first, last, temporary, refused)
                    if use_native and native is None:
                        package.verify()
                        native = NativeCoordinator(package.root / "bin/mpgreedy", adapter, reference, parts,
                                                   database.taxonomy, spec.profile, run / "logs" / "greedy-native",
                                                   check_cancelled=check, shared_tables=shared)
                    if native is not None:
                        summary = native.run_chunk(chunk if native_input is None else native_input, temporary / ARTIFACTS[0],
                            latent_output=temporary / ARTIFACTS[1], coverage_output=temporary / ARTIFACTS[2],
                            check_cancelled=check)
                    else:
                        summary = run_greedy_parts(chunk, reference, parts, adapter,
                            temporary / ARTIFACTS[0], temporary / "replay.sqlite",
                            latent_output=temporary / ARTIFACTS[1], coverage_output=temporary / ARTIFACTS[2],
                            check_cancelled=check,
                            progress=lambda message: controller._emit(run_id, RunState.RUNNING, 0,
                                f"Greedy: objects {first}–{last} of {objects}; {message}"))
                    classified += _publish_chunk(controller, work, spec, database, adapter, parts, first, last,
                                                 temporary, ready, identity, summary, check)
                show(f"Greedy: {last} of {objects} objects checked against all {len(parts)} parts", last=last == objects)
            if first_input.read(1) or second is not None and second.read(1):
                raise JobError("Canonical Greedy input has unexpected extra records")
        classified += search_groups(True)
        if use_levels:
            # Every chunk is published. A stop after the last publication, before its passes
            # were deleted, left them here, and a resume that finds every chunk published
            # never reaches the passes again: they go now, before the
            # final tables need the room.
            _drop_levels(work)
            groups.plan_file.unlink(missing_ok=True)
        if native is not None:
            native, closing = None, native
            closing.close()
    except BaseException as error:
        if workers is not None:  # nothing of the job may still run once this returns
            workers.abort()
        if native is not None:
            native.abort(error)
        if groups is not None:
            groups.abandon(error)
        raise
    finally:
        if second is not None:
            second.close()
    return GreedyChunks(root, objects, classified, len(parts), tuple(firsts))


def _publish_chunk(controller, work, spec, database, adapter, parts, first, last, temporary, ready, identity,
                   summary, check) -> int:
    controller._disk_check(work)
    count = ChunkWork(adapter, database, None, parts=parts, profile=spec.profile).seal(
        first, last, temporary, identity, summary, check)
    publish_directory(temporary, ready, check_cancelled=check)
    return count


def _publish_chunks(controller, run_id, run, work, spec, database, reference, adapter, parts, todo, summaries,
                    check, groups) -> int:
    """Publishes the chunks of a finished group: every one is sealed first, several at once, and only then are
    they given their names, in their order.

    Published one after another, the 45,800 chunks of the bee analysis took 37 minutes, and a Stop among them lost the
    group's passes: the chunks already published made the resumed group begin with another one. Now a Stop finds none
    of them published while they are sealed: the resume has the same group, keeps its passes and repeats the last
    replay. The names take some seconds, and a Stop is looked at after them."""
    groups.searched()
    controller._disk_check(work)
    objects, done, shown = sum(last - first + 1 for first, last, *_ in todo), 0, time.monotonic()
    workers = chunk_workers(controller, run_id, run, work, spec, database, reference, adapter,
                            dict(parts=parts, profile=spec.profile), len(todo), check)
    sealed = []
    try:
        for (first, last, temporary, identity, _), summary in zip(todo, summaries):
            sealed.append(workers.submit("seal", first, last, temporary, identity, summary))
            done += last - first + 1
            if time.monotonic() - shown >= 5:
                shown = time.monotonic()
                controller._disk_check(work)
                controller._emit(run_id, RunState.RUNNING, len(parts),
                                 f"Greedy levels: saving the answers, {done * 100 // max(1, objects)}% of the reads done")
        workers.close()
    except BaseException:
        workers.abort()
        raise
    for first, _, temporary, *_ in todo:
        publish_directory(temporary, work / "greedy-chunks" / f"{first:012d}")
    return sum(future.result() for future in sealed)


def record_digest(record: dict) -> str:
    """SHA-256 of a pass's progress record without its own digest, in one canonical JSON form."""
    body = {key: item for key, item in record.items() if key != "record_sha256"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def pass_order(order: list, number: int) -> list:
    """The parts of the job's pass `number` (0: the first, A) in the order the pass takes them:
    every other pass the reverse, so that a pass starts with the part the pass before ended with, while
    the kernel still holds that part's file in the page cache. The folds of the parts are joined with
    max / or, in any order (docs/greedy_levels_design.md); the order of a pass is fixed by its place in
    the job, so a resumed pass meets the order it began with."""
    return list(order) if number % 2 == 0 else list(order)[::-1]


class LevelPass:
    """One pass of Greedy by levels over the parts, resumable inside the pass.

    Every part answers the pass's requests alone (``search_part(part, requests, out, threads, prefetch)``,
    with its share of the job's threads and the part to read into the page cache once its
    own index is loaded: the one that takes its place in the window, None for the last ones); the folds
    of the parts are
    joined with max / or (``combine``), so their order does not matter
    (docs/greedy_levels_design.md). After each merged part the fold so far is kept as
    ``<name>.fold.partial`` with a progress record: the SHA-256 of the requests, the parts it
    holds and its own SHA-256. A stopped job that comes back with the same requests continues
    with the parts not merged yet. A listing pass (P1, P2) keeps each part's output file and its
    SHA-256 instead. Whatever does not match its SHA-256 is not used, and the pass then starts
    afresh, as before. A finished pass is sealed by the SHA-256 of its requests and outputs and is not run again.

    ``emit(message, done)`` shows progress: ``done`` is the number of parts this pass has merged
    (the window's parts counter; before, every Greedy message said 0, and a job of days showed
    "0 / 6" throughout). ``watch()`` is sliding_window's progress hook."""

    REPORT_SECONDS = 60.0

    def __init__(self, folder: Path, name: str, requests: Path, order: list, *, listing: bool, search_part, combine,
                 emit, parallel: int):
        self.folder, self.name, self.requests, self.order = folder, name, requests, list(order)
        self.listing, self.search_part, self.combine = listing, search_part, combine
        self.emit, self.parallel = emit, parallel
        self.partial = folder / f"{name}.fold.partial"
        self.final = folder / f"{name}.fold"
        self.progress = folder / f"{name}.progress.json"
        self.seal = folder / f"{name}.done.json"
        # watch(): the parts merged, the pass's request rows, the lines read of each fold so far
        self._merged: dict = {}
        self._rows: int | None = None
        self._lines: dict = {}
        self._shown = 0
        self._next_report: float | None = None

    def output(self, part) -> Path:
        # a part's fold is <name>.part.<part>, never <name>.fold.<part>. A database
        # may name a part «partial» or «combined-2» (catalog: [A-Za-z0-9][A-Za-z0-9_.-]*), and its fold
        # would then be the pass's fold so far or the file a merge writes, and the merge would read the
        # file it writes.
        return Path(f"{self.requests}.{part}") if self.listing else self.folder / f"{self.name}.part.{part}"

    def outputs(self) -> list[Path]:
        return [self.output(part) for part in self.order] if self.listing else [self.final]

    def _sealed(self, requests_sha: str) -> bool:
        try:
            stored = json.loads(self.seal.read_text(encoding="utf-8"))
            outputs = self.outputs()
            return (stored["requests"] == requests_sha and set(stored["outputs"]) == {p.name for p in outputs}
                    and all(p.is_file() and sha256_file(p) == stored["outputs"][p.name] for p in outputs))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return False

    def _kept(self, requests_sha: str) -> dict:
        """{part: output SHA-256 (listing) or None} that a stopped run of this pass finished."""
        try:
            stored = json.loads(self.progress.read_text(encoding="utf-8"))
            # the record checks itself too. The fold's SHA-256 says nothing about which
            # parts are in it, so a record that names one part more would skip a part never searched.
            if (stored.get("record_sha256") != record_digest(stored) or stored.get("requests") != requests_sha
                    or stored.get("listing") is not self.listing):
                return {}
            if self.listing:
                return {part: digest for part, digest in stored["outputs"].items()
                        if part in self.order and self.output(part).is_file()
                        and sha256_file(self.output(part)) == digest}
            merged = stored["parts"]
            # parts are merged in the pass's order (sliding_window), so a fold holds its first parts
            if not merged or merged != self.order[:len(merged)]:
                return {}
            # A stop between the last part's rename to the final fold and the seal leaves it there.
            for candidate in (self.partial, self.final):
                if candidate.is_file() and sha256_file(candidate) == stored["fold_sha256"]:
                    if candidate == self.final:
                        os.replace(self.final, self.partial)
                    return dict.fromkeys(merged)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        return {}

    def watch(self) -> None:
        """At most once a minute, the share of the pass's requests answered so far: the parts
        merged, and the lines the folds of the other parts have written (a fold writes one line per
        request row, in order), so that a pass of hours shows it moves. Only a display: nothing here
        decides what is searched or kept, and a file it cannot read is left for the next time."""
        now = time.monotonic()
        if self._next_report is None or now < self._next_report:
            return
        self._next_report = now + self.REPORT_SECONDS
        try:
            if self._rows is None:
                self._rows = count_lines(self.requests)
            answered = sum(self._rows if part in self._merged else min(self._rows, self._fold_lines(part))
                           for part in self.order)
        except OSError:
            return
        total = self._rows * len(self.order)
        # never back (a fold that has just become the pass's fold is no longer read) and never 100
        # before the pass is sealed
        self._shown = max(self._shown, min(99, answered * 100 // total if total else 99))
        self.emit(f"Greedy levels: pass {self.name}, {self._shown}% of its requests answered "
                  f"({len(self._merged)} of {len(self.order)} parts done)", len(self._merged))

    def _fold_lines(self, part) -> int:
        """Lines of a part's fold so far, read on from where the last look stopped."""
        offset, lines = self._lines.get(part, (0, 0))
        try:
            with open(self.output(part), "rb") as handle:
                if os.fstat(handle.fileno()).st_size < offset:  # written afresh
                    offset, lines = 0, 0
                handle.seek(offset)
                while chunk := handle.read(1 << 20):
                    lines += chunk.count(b"\n")
                    offset += len(chunk)
        except FileNotFoundError:
            return lines
        self._lines[part] = (offset, lines)
        return lines

    def run(self, window) -> None:
        """``window(numbers, search, merge)`` runs the parts (sliding_window: merge in order)."""
        requests_sha = sha256_file(self.requests)
        if self._sealed(requests_sha):
            self.emit(f"Greedy levels: pass {self.name} kept from the stopped run", len(self.order))
            return
        self.seal.unlink(missing_ok=True)
        merged = self._kept(requests_sha)
        self._merged = merged
        if not merged:
            self.progress.unlink(missing_ok=True)
        if self.listing:
            # outputs of parts a stopped run did not finish: searched again, and gone now so that
            # watch() does not count them before their search starts
            for part in self.order:
                if part not in merged:
                    self.output(part).unlink(missing_ok=True)
        else:
            # pieces of an interrupted pass (<name>.fold.<part> in older versions)
            for stale in [*self.folder.glob(f"{self.name}.fold*"), *self.folder.glob(f"{self.name}.part.*")]:
                if not (merged and stale == self.partial):
                    stale.unlink()
        has_fold = [bool(merged) and not self.listing]

        remaining = [number for number in range(1, len(self.order) + 1) if self.order[number - 1] not in merged]
        # sliding_window starts the parts in this order, `parallel` at a time, so the part that
        # starts when a part's slot frees is `parallel` places on; it is the one worth reading ahead
        following = {number: self.order[remaining[k + self.parallel] - 1]
                     for k, number in enumerate(remaining) if k + self.parallel < len(remaining)}

        def search(number, threads):
            part = self.order[number - 1]
            out = self.output(part)
            out.unlink(missing_ok=True)
            self.search_part(part, self.requests, out, threads, following.get(number))

        def merge(number):
            part = self.order[number - 1]
            out = self.output(part)
            if self.listing:
                fsync_paths([out])
                merged[part] = sha256_file(out)
                record = {"requests": requests_sha, "listing": True, "outputs": dict(merged)}
            else:
                if has_fold[0]:
                    combined = self.folder / f"{self.name}.fold.combined-{number}"
                    self.combine(self.requests, self.partial, out, combined)
                    fsync_paths([combined])
                    os.replace(combined, self.partial)
                    out.unlink()
                else:
                    fsync_paths([out])
                    os.replace(out, self.partial)
                    has_fold[0] = True
                fsync_paths([self.partial])
                merged[part] = None
                record = {"requests": requests_sha, "listing": False, "parts": list(merged),
                          "fold_sha256": sha256_file(self.partial)}
            record["record_sha256"] = record_digest(record)
            atomic_json(self.progress, record)
            self.emit(f"Greedy levels: pass {self.name}, {part} done ({len(merged)} of {len(self.order)})", len(merged))

        if merged:
            self.emit(f"Greedy levels: pass {self.name}, {len(merged)} of {len(self.order)} parts kept from the "
                      f"stopped run, {self.parallel} parts at once", len(merged))
        else:
            self.emit(f"Greedy levels: pass {self.name}, {self.parallel} parts at once", 0)
        self._next_report = time.monotonic() + self.REPORT_SECONDS
        if remaining:
            window(remaining, search, merge)
        if not self.listing:
            os.replace(self.partial, self.final)
        atomic_json(self.seal, {"requests": requests_sha,
                                "outputs": {p.name: sha256_file(p) for p in self.outputs()}})
        self.progress.unlink(missing_ok=True)


# what mpgreedy holds while it plans or replays one chunk of Greedy by levels: that chunk's
# rows of every level file it reads (it expands each B row into one key per letter) and the chunk's
# own objects. Measured on the medium fixture (8,151 pairs, 34 chunks, 4.4 MB of level files a
# chunk): a replay session 472-485 MiB against 359 MiB without the levels, so ~30 bytes of memory
# per byte of a chunk's rows. The factor allows twice that and a margin as large again. The chunk
# is the largest one, not an average one: a chunk's rows grow with its
# reads, so its share of the level files is taken as its share of the chunks' inputs. A chunk holds
# up to CHUNK_OBJECTS objects and CHUNK_SEQUENCE_BYTES of records, but one long read alone up to
# MAX_CHUNK_BYTES, so the chunks of long reads differ many times over. A replay session holds the
# parsed taxonomy (coordinator_memory_mb) as well, and the floor of every object of its group (an
# unordered_map of 14-character ids: under 100 bytes each). The level tables of mpgreedy v10
# take a planner ~35 bytes a byte of its chunk's earlier request rows (v9: ~21), still within the factor.
FLOOR_BYTES = 128
REPLAY_STATE_FACTOR = 80


def chunk_state_mb(share: float, level_bytes: int) -> float:
    """MiB that a chunk holding `share` of `level_bytes` of level files takes at once."""
    return REPLAY_STATE_FACTOR * level_bytes * share / 1048576 + 64


def largest_share(inputs) -> float:
    """The largest chunk's share of the chunks' inputs (files)."""
    sizes = [Path(path).stat().st_size for path in inputs]
    return max(sizes, default=0) / max(1, sum(sizes))


def replay_session_mb(nodes_bytes: int, objects: int, share: float, level_bytes: int) -> float:
    """MiB of one replay session over `objects` objects in all, reading `level_bytes` of level
    files (requests, folds and listing rows), of which its largest chunk holds `share`."""
    from metapool.results.greedy_replay import coordinator_memory_mb
    return coordinator_memory_mb(nodes_bytes) + objects * FLOOR_BYTES / 1048576 + chunk_state_mb(share, level_bytes)


def oracle_bytes(oracle: list[str], parts) -> int:
    """Bytes of the level files named by mpgreedy's oracle options (--level REQUESTS:FOLD,
    --listing REQUESTS with its rows REQUESTS.<part>; --thresholds is counted as floors)."""
    total, options = 0, iter(oracle)
    for option in options:
        value = next(options)
        if option == "--level":
            requests, _, fold = value.rpartition(":")  # as mpgreedy splits it
            total += Path(requests).stat().st_size + Path(fold).stat().st_size
        elif option == "--listing":
            total += Path(value).stat().st_size + sum(Path(f"{value}.{part}").stat().st_size for part in parts)
    return total


def plan_ranges(count: int, planners: int) -> list[tuple[int, int]]:
    """[first, last) of `count` chunks for up to `planners` planners, contiguous and in order."""
    planners = max(1, min(count, planners))
    base, extra = divmod(count, planners)
    ranges, start = [], 0
    for index in range(planners):
        size = base + (1 if index < extra else 0)
        ranges.append((start, start + size))
        start += size
    return ranges


def count_lines(path: Path) -> int:
    lines = 0
    with open(path, "rb") as handle:
        while chunk := handle.read(1 << 20):
            lines += chunk.count(b"\n")
    return lines


def _note_room(run: Path, note: dict) -> None:
    """logs/greedy-levels-room.jsonl: what a group's passes hold and are expected to write before each pass,
    and the room for it. A note only: nothing reads it, and a disk too full for it is not its business."""
    try:
        with open(run / "logs" / "greedy-levels-room.jsonl", "a", encoding="utf-8", newline="\n") as log:
            log.write(json.dumps({**note, "time": utc_now()}) + "\n")
    except OSError:
        pass


def _run_group(controller, run_id, run, work, spec, database, reference, adapter, package, parts, todo, check,
               groups) -> tuple[int, int]:
    """One group of a levels job: its passes, replay and publication. Returns the reads classified and
    the chunks searched: the first ones of ``todo``, fewer than all when the disk made the group smaller."""
    objects = sum(last - first + 1 for first, last, _, _, _ in todo)
    kept = len(todo)

    def search() -> int:
        nonlocal kept
        while True:
            try:
                return _run_levels(controller, run_id, run, work, spec, database, reference, adapter, package, parts,
                                   todo[:kept], check, groups)
            except LevelsCut as cut:  # entered again as a resumed job enters it: the passes cut are kept
                kept = cut.chunks
    classified = groups.run(search, objects)
    return classified, kept


def _run_levels(controller, run_id, run, work, spec, database, reference, adapter, package, parts, todo, check,
                groups) -> int:
    """Greedy by levels over the prepared chunks in ``todo`` (results/greedy_levels.py). Raises LevelsCut when the
    group goes on with fewer of them (`hold`)."""
    from metapool.results.greedy_levels import listing_pages, part_pipeline, stages, tables_shared
    from metapool.results.greedy_replay import LISTING_FIRST_PAGE, part_memory_mb
    from .parallel_parts import parts_at_once, sliding_window
    profile = {"min_length": spec.profile.min_length, "min_score": spec.profile.min_score,
               "mismatches": spec.profile.mismatches}
    folder = work / "greedy-levels"
    chunks = [(f"{first:012d}", temporary / "levels-input.tsv") for first, _, temporary, _, _ in todo]
    package.verify()
    tool = str(package.root / "bin/mpgreedy")
    frontier = str(adapter.engine.executable("frontier"))
    engine_root = str(adapter.engine.root)
    order = list(parts)
    pins = {part.part_id: part.sha256 for part in database.parts}
    # the passes of a stopped job are kept when everything they depend on is the
    # same: the chunks (prepared again on resume, byte-identical), the search profile,
    # the parts and the tools. Each finished pass is sealed by the SHA-256 of its requests
    # and outputs; a resumed job runs the cheap plans again and skips every pass whose
    # requests and outputs match its seal. Anything else starts the folder afresh.
    identity = {"protocol": "metapool-greedy-levels-resume-v1", "profile": profile, "order": order, "pins": pins,
                "chunks": [[name, sha256_file(path)] for name, path in chunks],
                "tool": sha256_file(package.root / "tools.json"), "frontier": sha256_file(frontier)}
    try:
        kept = json.loads((folder / "identity.json").read_text(encoding="utf-8")) == identity
    except (OSError, ValueError):
        kept = False
    if not kept:
        others = folder.exists()
        if others:
            shutil.rmtree(folder)
        folder.mkdir()
        atomic_json(folder / "identity.json", identity)
        if others:  # the plan was this group's but the passes were not (another tool, say): not its cost
            groups.recount(sum(Path(path).stat().st_size for _, path in chunks))
    else:
        # written by the first plan after A (cheap); a stop while it was written would
        # leave it torn, so it is always planned again (the same bytes)
        (folder / "thresholds.tsv").unlink(missing_ok=True)
    nodes = Path(database.taxonomy).stat().st_size
    largest = largest_share(path for _, path in chunks)  # sets the memory of a plan or a replay
    need = max(part_memory_mb(Path(index).stat().st_size, nodes) for index in parts.values())
    parallel = parts_at_once(spec.memory_budget_mb, need, spec.profile.threads, len(order))
    runner = adapter.runner
    logs = run / "logs"
    # a frontier v4 build answers a part's requests in its share of the threads (the same bytes)
    threaded = getattr(adapter, "frontier_threads", False) is True
    # a frontier v5 build reads the next part into the page cache once its own part is loaded
    prefetching = getattr(adapter, "frontier_prefetch", False) is True
    # a frontier v6 build reads its part's index in place (mapped): no copy holds it. When the database
    # does not fit in memory, a part's pages are dropped once its search has ended, so that the next part is
    # read into that memory, but for the last parts of a pass: they start the next one (pass_order) and are
    # dropped after it, or once no pass follows in the group unless the next group's (or job's) first pass
    # starts with them. runtime/read_ahead.py; logs/greedy-levels-released.jsonl.
    finished_parts = FinishedParts(parts, logs / "greedy-levels-released.jsonl",
                                   in_place=getattr(adapter, "index_in_place", False) is True)
    passes_run = [0]

    def run_pass(name, requests, listing=False):
        level_order = pass_order(order, passes_run[0])  # every other pass the reverse
        passes_run[0] += 1
        keep = set(level_order[-parallel:])  # they start the next pass

        def search_part(part, pass_requests, out, threads, prefetch=None):
            if sha256_file(parts[part]) != pins[part]:
                raise JobError(f"Pinned database part {part} changed")
            ahead = str(parts[prefetch]) if prefetching and prefetch is not None else None
            try:
                runner.run(part_pipeline(tool, frontier, engine_root, str(parts[part]), pass_requests, out,
                                         threads=threads if threaded else None, prefetch=ahead), cwd=engine_root,
                           stdout=logs / f"greedy-levels-{name}-{part}.stdout.log",
                           stderr=logs / f"greedy-levels-{name}-{part}.stderr.log", group_memory=True)
            finally:
                finished_parts.finished(part, name, part in keep)  # its session is gone

        def combine(pass_requests, first, second, out):
            runner.run([tool, "combine", "--requests", str(pass_requests), "--a", str(first), "--b", str(second),
                        "--out", str(out)], cwd=str(folder), stdout=logs / f"greedy-levels-{name}-combine.log",
                       stderr=logs / f"greedy-levels-{name}-combine.err.log")

        level_pass = LevelPass(folder, name, requests, level_order, listing=listing, search_part=search_part,
                               combine=combine, parallel=parallel,
                               emit=lambda message, done: controller._emit(run_id, RunState.RUNNING, done, message))

        def window(numbers, search, merge):
            sliding_window(numbers, parallel, spec.profile.threads, search=search, merge=merge,
                           before_start=lambda number: controller._check_cancelled(), check=check,
                           progress=lambda running, merged: level_pass.watch(),
                           stop_running=getattr(runner, "stop_running", lambda: None))
        level_pass.run(window)

    chunk_list = folder / "chunks.tsv"
    chunk_list.write_text("".join(f"{name}\t{path}\n" for name, path in chunks), encoding="utf-8")
    thresholds = folder / "thresholds.tsv"

    def plan(stage, earlier):
        """mpgreedy plan (C++; byte-identical to results/greedy_levels.write_stage_requests);
        `earlier`: the --level options of the passes before it.

        The planner writes a chunk's rows from that chunk's reads and its own rows of the
        earlier passes, which it reaches by reading past the rows of the chunks before it
        (PlanCursor.block). So contiguous ranges of chunks are planned by several planners at once,
        one CPU thread each, and joined in chunk order: the bytes one planner writes. A piece is
        appended and deleted as soon as the pieces before it are in, so the disk holds the stage's
        requests and a few pieces at most. As many planners as the memory limit holds beside its
        reserve, each holding one chunk's rows of the earlier passes (chunk_state_mb)."""
        check()
        requests = folder / f"{stage}.requests"
        requests.unlink(missing_ok=True)  # written again on resume (the same bytes when nothing changed)
        for stale in folder.glob(f"plan-{stage}-*"):  # the pieces of a stopped plan
            stale.unlink()
        command = [tool, "plan", "--stage", stage, "--folder", str(folder), "--min-length", str(profile["min_length"]),
                   "--min-score", str(profile["min_score"]), "--mismatches", str(profile["mismatches"])]
        floors = stage != "A" and not thresholds.exists()
        ranges = plan_ranges(len(chunks), parts_at_once(spec.memory_budget_mb,
                                                        chunk_state_mb(largest, oracle_bytes(earlier, order)),
                                                        spec.profile.threads, len(chunks)))
        if len(ranges) == 1:
            command += ["--chunks", str(chunk_list), "--out", str(requests)]
            if floors:
                command += ["--floors", str(thresholds)]
            runner.run(command, cwd=str(folder), stdout=logs / f"greedy-levels-plan-{stage}.log",
                       stderr=logs / f"greedy-levels-plan-{stage}.err.log")
            return requests
        pieces = {}
        for number, (first, last) in enumerate(ranges, 1):
            key = chunks[first][0]
            listing = folder / f"plan-{stage}-{key}.chunks"
            listing.write_text("".join(f"{name}\t{path}\n" for name, path in chunks[first:last]), encoding="utf-8")
            pieces[number] = (key, listing, folder / f"plan-{stage}-{key}.requests",
                              folder / f"plan-{stage}-{key}.floors" if floors else None)

        def search(number, threads):
            key, listing, out, floor = pieces[number]
            runner.run(command + ["--chunks", str(listing), "--out", str(out)]
                       + (["--floors", str(floor)] if floor is not None else []), cwd=str(folder),
                       stdout=logs / f"greedy-levels-plan-{stage}-{key}.log",
                       stderr=logs / f"greedy-levels-plan-{stage}-{key}.err.log")

        joined = open(requests, "wb")
        floor_file = open(thresholds, "wb") if floors else None  # torn by a stop: deleted when the job resumes
        try:
            def merge(number):
                _, listing, out, floor = pieces[number]
                for piece, target in ((out, joined), (floor, floor_file)):
                    if piece is not None:
                        with open(piece, "rb") as source:
                            while block := source.read(1 << 20):  # Stop is seen within a piece
                                check()
                                target.write(block)
                        piece.unlink()
                listing.unlink()
            sliding_window(list(pieces), len(pieces), len(pieces), search=search, merge=merge,
                           before_start=lambda number: controller._check_cancelled(), check=check,
                           stop_running=getattr(runner, "stop_running", lambda: None))
        finally:
            joined.close()
            if floor_file is not None:
                floor_file.close()
        return requests

    levels = []
    names = stages(profile["mismatches"])
    weights = [last - first + 1 for first, last, _, _, _ in todo]  # the objects of each chunk

    def hold(name):
        """Before pass `name` (its requests are written), the group is cut to the chunks the disk can hold to
        the end: LevelsCut, and the caller comes back with those. A pass that a stopped run began is left alone:
        the files after it may be here already."""
        if any((folder / f"{name}.{kind}.json").exists() for kind in ("done", "progress")):
            return
        sizes = {stage: (folder / f"{stage}.requests").stat().st_size
                 for stage in (names[:names.index(name) + 1] if name in names else names)}
        held = sum(sizes.values()) + sum(path.stat().st_size for path in folder.glob("*.fold"))
        coming = sum(weights) * (PUBLISHED_PER_OBJECT + LISTING_PER_OBJECT)
        if name in names:
            coming = to_come(names, name, sizes, parallel, coming)
        inputs = [Path(path).stat().st_size for _, path in chunks]
        kept = groups.fit(name, inputs, weights, held, coming)
        _note_room(run, {"pass": name, "first": todo[0][0], "reads": sum(weights), "requests": sizes, "held": held,
                         "coming": round(coming), "room": groups.room_left(), "chunks": len(chunks), "kept": kept})
        if kept == len(chunks):
            return
        groups.cut(sum(weights[:kept]), kept, coming)
        # only the passes before this one: they were run or checked against their seals just now, and a cut seals
        # what it keeps anew
        cut_passes(folder, names[:names.index(name)] if name in names else names, kept, check)
        groups.recount(_tree_bytes(folder) + sum(inputs[:kept]), sum(weights[:kept]))
        raise LevelsCut(kept)

    for name in names:
        controller._emit(run_id, RunState.RUNNING, 0, f"Greedy levels: planning {name}")
        requests = plan(name, levels)
        if name != "A":  # the first pass says nothing yet about the others
            hold(name)
        run_pass(name, requests)
        levels += ["--level", f"{requests}:{folder / (name + '.fold')}"]
    if not thresholds.exists():
        plan("F", levels)
    common = levels + ["--thresholds", str(thresholds)]
    # the replays in several mpgreedy sessions at once, one CPU thread each (one session did every
    # chunk before, on one thread of the job's for hours on a large sample). A session replays each
    # chunk alone, from its own reads and its own rows of the level files, which it reaches by reading
    # past the rows of the chunks before it (load_oracle), so a contiguous range of chunks per session,
    # joined in order, gives the bytes one session gives. As many sessions as the memory limit holds
    # beside its reserve (parts_at_once), each as replay_session_mb estimates it.
    objects = sum(weights)

    def in_sessions(items, label, oracle, work, message):
        """work(session, item) for every item (one per chunk of todo, in order); the results in that order."""
        session_mb = replay_session_mb(nodes, objects, largest, oracle_bytes(oracle, order))
        ranges = plan_ranges(len(items), parts_at_once(spec.memory_budget_mb, session_mb, spec.profile.threads,
                                                       len(items)))
        results, stop, done, shown = {}, threading.Event(), [0], [0.0]
        lock = threading.Lock()

        def search(number, threads):
            first, last = ranges[number - 1]
            session = NativeCoordinator(package.root / "bin/mpgreedy", adapter, reference, parts, database.taxonomy,
                                        spec.profile, logs / (label if len(ranges) == 1 else f"{label}-{number:06d}"),
                                        check_cancelled=check, oracle=oracle, shared_tables=tables_shared(package))
            try:
                values = []
                for index in range(first, last):
                    if stop.is_set():  # a sibling failed: its error is the one reported
                        raise JobError("Greedy replay stopped with another session")
                    values.append(work(session, items[index]))
                    with lock:
                        done[0] += weights[index]  # the reads, not the chunks
                session.close()
            except BaseException as error:
                session.abort(error)
                raise
            results[number] = values

        def progress(running, merged):
            if time.monotonic() - shown[0] >= 5:  # this thread only: the run record is not locked
                shown[0] = time.monotonic()
                with lock:
                    percent = done[0] * 100 // max(1, objects)
                controller._emit(run_id, RunState.RUNNING, len(order),
                                 message.format(percent=percent, sessions=len(ranges)))

        def stop_all():
            stop.set()
            runner.stop_running()
        if items:
            sliding_window(list(range(1, len(ranges) + 1)), len(ranges), len(ranges), search=search,
                           merge=lambda number: None, before_start=lambda number: controller._check_cancelled(),
                           progress=progress, check=check, stop_running=stop_all)
        return [value for number in sorted(results) for value in results[number]]

    listing_page = getattr(adapter, "greedy_listing_page", LISTING_FIRST_PAGE)
    words = [row for rows in in_sessions(
        chunks, "greedy-levels-deferred", common + ["--defer-listing", "1"],
        lambda session, chunk: [f"{chunk[0]}\tL\t{word}\t0\t{session.listing_page}"
                                for word in session.words(chunk[1], chunk[0])],
        "Greedy levels: first replay, {percent}% of the reads done ({sessions} at once)") for row in rows]
    listings = []
    if words:
        first_page = folder / "P1.requests"
        first_page.write_text("".join(f"{w}\n" for w in dict.fromkeys(words)), encoding="ascii")
        hold("P1")
        run_pass("P1", first_page, listing=True)
        listings += ["--listing", str(first_page)]
        pages = listing_pages(first_page, order, listing_page)
        if pages:
            more = folder / "P2.requests"
            more.write_text("".join(f"{p}\n" for p in pages), encoding="ascii")
            run_pass("P2", more, listing=True)
            listings += ["--listing", str(more)]
    # no pass follows in this group; the parts the next group's first pass (A) starts with stay
    finished_parts.end(keep=set(pass_order(order, 0)[:parallel]))

    def replay(session, entry):
        first, last, temporary, chunk_identity, chunk = entry
        summary = session.run_chunk(chunk, temporary / ARTIFACTS[0], latent_output=temporary / ARTIFACTS[1],
                                    coverage_output=temporary / ARTIFACTS[2], check_cancelled=check,
                                    key=f"{first:012d}")
        # this chunk's input has had its last reader — every plan, the deferred
        # replay and the listings are done, and run_chunk verified it again after the
        # replay. Publication reads only the artifacts, and a resume prepares an
        # unpublished chunk again, so it goes now rather than at publication.
        if isinstance(chunk, NativeInput):
            Path(chunk.path).unlink(missing_ok=True)
        return summary
    # every chunk first, then publication: a stop in the final replay leaves the
    # same chunks to do, so a resumed job keeps the passes and repeats only this replay
    # (it loads no part).
    if todo:
        controller._emit(run_id, RunState.RUNNING, len(order),
                         f"Greedy levels: objects {todo[0][0]}–{todo[-1][1]}; final replay")
    summaries = in_sessions(todo, "greedy-levels-final", common + listings + ["--defer-listing", "0"], replay,
                            "Greedy levels: final replay, {percent}% of the reads done ({sessions} at once)")
    classified = _publish_chunks(controller, run_id, run, work, spec, database, reference, adapter, parts, todo,
                                 summaries, check, groups)
    shutil.rmtree(folder)
    return classified


def collect_chunks(chunks, destination, check):
    """Stream all certified chunk artifacts into the final result directory. What a chunk was sealed with is what
    the result gets: the bytes are hashed as they are copied, so a file that changed after its chunk was published
    (a disk that wrote it wrongly, another hand) stops the job instead of entering the answer. A resumed run reads
    the whole chunk against its checkpoint before this (_inventory)."""
    for name in ARTIFACTS:
        with (destination / name).open("xb") as output:
            for first in chunks.firsts:
                folder = chunks.root / f"{first:012d}"
                try:
                    sealed = json.loads((folder / "checkpoint.json").read_text(encoding="utf-8"))["files"][name]
                except (OSError, ValueError, KeyError, TypeError) as error:
                    raise JobError(f"Greedy chunk {first:012d}: no certificate of {name} ({error})") from error
                digest = hashlib.sha256()
                with (folder / name).open("rb") as source:
                    while block := source.read(1024 * 1024):
                        check()
                        digest.update(block)
                        output.write(block)
                if digest.hexdigest() != sealed.get("sha256"):
                    raise JobError(f"Greedy chunk {first:012d}: {name} changed after the chunk was certified")
            output.flush()
            os.fsync(output.fileno())
    return chunks
