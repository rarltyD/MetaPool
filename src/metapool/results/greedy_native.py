"""Greedy over all parts with the native coordinator (native/greedy/mpgreedy.cpp).

mpgreedy is a C++ port of greedy_replay._Replay for the frontier v3 listing
protocol with every part resident. One mpgreedy session serves a whole job: it
starts one frontier session per part (each part index is loaded once per job,
not once per chunk) and answers one prepared chunk per request. Python keeps
the native preparation, the checks around each chunk, the three chunk
artifacts (same format as run_greedy_parts) and the checkpoints.
"""

from __future__ import annotations

from dataclasses import dataclass
import io
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import uuid
from typing import Callable, Mapping

from metapool.core.models import KaijuProfile
from metapool.engines.kaiju.output import LocalResult
from metapool.results.greedy_replay import (
    LISTING_FIRST_PAGE, LISTING_MAX_PAGE, PIPELINE_OBJECTS, PROTOCOL_V3, GreedyLimits, GreedyPrepared,
    GreedyReplayError, GreedyReplaySummary, _identity, replay_protocol,
)
from metapool.results.mem_replay import AMINO_ACIDS, _hash, _noop

PROTOCOL = "metapool-greedy-coordinator-1"
READY = b"R\tmetapool-greedy-coordinator-1\n"
ALPHABET = "ACDEFGHIKLMNPQRSTVWY"  # diagonal column order of the chunk input


@dataclass(frozen=True)
class NativeInput:
    """A chunk's mpgreedy input, pinned the moment it was written.

    Greedy by levels holds every chunk until its last pass ends. The passes and the
    final replay read only this file. So once it is written, the prepared SQLite and
    Kaiju's preparation behind it are not needed — they would be 75 % of a levels
    job's peak on disk (`tests/runtime/measure_greedy_disk.py`). What
    `GreedyPrepared.verify` checks of them the final replay checks here: the profile, the
    limits and the reference the preparation was made against, and that the bytes
    mpgreedy reads are the bytes written from that validated preparation.
    """
    path: Path
    sha256: str
    profile: KaijuProfile
    objects: int
    limits: GreedyLimits
    reference_sha256: str

    def verify(self, reference, check: Callable[[], None] = _noop) -> None:
        if reference.sha256 != self.reference_sha256 or _hash(self.path, check) != self.sha256:
            raise GreedyReplayError("Pinned Greedy chunk input/reference changed")
        # The pack's own files, as GreedyPrepared.verify ends with: its manifest pin alone
        # would let a changed .tax of the same size through, and mpgreedy reads the taxids
        # from it.
        reference.verify(check)

    def object_list(self, check: Callable[[], None] = _noop) -> list[tuple[int, str, str | None]]:
        """The objects in order, exactly as `_write_input` returned them when it wrote the file."""
        objects = []
        with Path(self.path).open("rb") as stream:
            for number, line in enumerate(stream, 1):
                if number % 4096 == 0:
                    check()
                if not line.startswith(b"O\t"):
                    continue
                fields = line.decode("ascii").rstrip("\n").split("\t")
                if len(fields) != 4 or not fields[1].isdigit() or not fields[2]:
                    raise GreedyReplayError("Malformed object row in a pinned chunk input")
                objects.append((int(fields[1]), fields[2], fields[3] or None))
        if len(objects) != self.objects:
            raise GreedyReplayError("Pinned chunk input lacks objects of its preparation")
        return objects


def native_supported(adapter) -> bool:
    """The native coordinator speaks frontier v3 over resident sessions only."""
    return (getattr(adapter, "frontier_sessions", False) is True and replay_protocol(adapter) == PROTOCOL_V3
            and getattr(adapter, "greedy_keep_protocol", False) is not True)


# mpgreedy builds with `prepare`: Kaiju's -P rows of a chunk straight into its chunk input
NATIVE_PREPARE_BUILDS = frozenset({"mpgreedy-v9-linux-ubuntu24-v1", "mpgreedy-v10-linux-ubuntu24-v1",
                                   "mpgreedy-v11-linux-ubuntu24-v1", "mpgreedy-v12-linux-ubuntu24-v1",
                                   "mpgreedy-v12-linux-ubuntu24-v2"})
PREPARE_LOGS = ("native-prepare.stdout.log", "native-prepare.stderr.log")
STATE_SHARE = 16  # the tool takes a preparation of at most 1/16 of the Python's state quota (see native_prepare)


class NativePrepareRefused(GreedyReplayError):
    """`mpgreedy prepare` did not accept a chunk's preparation; the Python reads it instead."""


def prepare_supported(package) -> bool:
    """The pinned mpgreedy package writes a chunk's input from Kaiju's preparation itself."""
    return package is not None and Path(package.root).name in NATIVE_PREPARE_BUILDS


def native_prepare(tool: str | Path, runner, preparation: str | Path, first: int, count: int, path: str | Path,
                   profile: KaijuProfile, reference, *, shared_tables: bool, limits: GreedyLimits = GreedyLimits(),
                   check: Callable[[], None] = _noop) -> NativeInput:
    """One chunk's input written by `mpgreedy prepare` from Kaiju's -P rows, pinned there and then.

    The Python's way goes through `prepare_greedy` (Kaiju's rows checked and loaded into SQLite) and
    `write_input` (the SQLite written out as this input): 1.3 s a chunk of 256 read pairs on a server,
    hours of an analysis of millions of reads before its first pass. The tool
    accepts only rows `prepare_greedy` accepts and writes the bytes `write_input` writes from them
    (tests/runtime/check_native_prepare.py: real preparations byte for byte, and changed ones: whatever
    it accepts the Python accepts and writes the same). It refuses the few forms Kaiju never writes
    but the Python takes (a query length with a space, a number of more than 19 digits): then this
    raises NativePrepareRefused and the caller reads the preparation with `prepare_greedy`, which
    accepts it under its own rules or refuses it with its own message. Nothing is ever dropped.

    The objects are the job's, `mp` and twelve digits from `first`; the chunk input names them in
    order, which is checked here. The reference is verified on both sides, as `prepare_greedy` does.
    """
    if profile.mode != "greedy":
        raise GreedyReplayError("A Greedy profile is required")
    if count < 1 or count > limits.max_objects:
        raise GreedyReplayError("Chunk object count/ID exceeds supported bounds")
    # the tool runs in the input's folder: relative paths would name other files there
    preparation, path = Path(os.path.abspath(preparation)), Path(os.path.abspath(path))
    # What the Python could refuse on grounds other than the rows stays the Python's to judge: a `.gz` name (it reads
    # the file as gzip), a line bound its reader cannot take, and its SQLite state quota. The
    # tool keeps no SQLite; the Python's state was 3.7–13.9 times its preparation on 111 real chunks (at most 8.2 on
    # those over 500 KB, 6.6 on the largest of 1 MB; 120 KB at least), so a quota below the default one, or a preparation over 1/STATE_SHARE of the quota (512 MiB of the default
    # 8 GiB), sends the chunk to the Python.
    if preparation.suffix == ".gz":
        raise NativePrepareRefused("A compressed preparation is read by the Python")
    if limits.max_line_bytes >= sys.maxsize:
        raise NativePrepareRefused("This line bound is past the Python's reader")
    if (limits.max_state_bytes < GreedyLimits().max_state_bytes
            or preparation.stat().st_size * STATE_SHARE > limits.max_state_bytes):
        raise NativePrepareRefused("The Python judges this preparation against its state quota")
    stdout, stderr = (path.parent / name for name in PREPARE_LOGS)
    for existing in (path, stdout, stderr):  # a refusal removes them: never another's file
        if os.path.lexists(existing):
            raise FileExistsError(f"{existing} already exists; a chunk input is never overwritten")
    reference.verify(check)
    source_hash = _hash(preparation, check)  # as prepare_greedy: a preparation changed meanwhile is refused
    command = [str(tool), "prepare", "--input", str(preparation), "--output", str(path),
               "--first", str(first), "--count", str(count),
               "--min-length", str(profile.min_length), "--min-score", str(profile.min_score),
               "--seg", "1" if profile.seg_filter else "0", "--score-sets", "1" if shared_tables else "0",
               "--max-fragment-residues", str(limits.max_fragment_residues),
               "--max-line-bytes", str(limits.max_line_bytes), "--max-objects", str(limits.max_objects)]
    try:
        try:
            runner.run(command, cwd=str(path.parent), stdout=stdout, stderr=stderr)
        except subprocess.CalledProcessError as error:
            path.unlink(missing_ok=True)
            reason = stderr.read_bytes()[-2000:].decode("utf-8", "replace").strip() if stderr.is_file() else ""
            if error.returncode != 1:  # killed, or a usage error: not the tool's refusal
                raise GreedyReplayError(f"mpgreedy prepare ended with {error.returncode}: {reason}") from error
            raise NativePrepareRefused(reason or f"mpgreedy prepare exited {error.returncode}") from error
        except BaseException:  # stopped, or over the memory limit: no half-written input stays
            path.unlink(missing_ok=True)
            raise
    finally:
        for log in (stdout, stderr):
            log.unlink(missing_ok=True)
    try:
        reference.verify(check)
        if _hash(preparation, check) != source_hash:
            raise GreedyReplayError("Native preparation changed during validation")
        pinned = NativeInput(path, _hash(path, check), profile, count, limits, reference.sha256)
        objects = pinned.object_list(check)
        if [(ordinal, object_id) for ordinal, object_id, _ in objects] != [
                (number, f"mp{first + number - 1:012d}") for number in range(1, count + 1)]:
            raise GreedyReplayError("Native chunk input names other objects than its chunk")
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return pinned


class NativeCoordinator:
    """One mpgreedy session (and one frontier session per part) for a whole job."""

    def __init__(self, tool: str | Path, adapter, reference, parts: Mapping[str, str | Path], nodes: str | Path,
                 profile, log_dir: str | Path, *, limits: GreedyLimits = GreedyLimits(),
                 frontier: list[str] | None = None, width: int = PIPELINE_OBJECTS,
                 check_cancelled: Callable[[], None] | None = None, oracle: list[str] | None = None,
                 shared_tables: bool = False):
        """oracle: mpgreedy's level options (--level/--listing/--thresholds): the
        replay answers from the folds of the Greedy-by-levels passes and starts no
        part session (results/greedy_levels.py). shared_tables: the tool reads score
        sets (mpgreedy v6), so the inputs it is given carry each table once."""
        self.shared_tables = shared_tables
        if not native_supported(adapter):
            raise GreedyReplayError("The native Greedy coordinator needs frontier v3 sessions")
        if profile.mode != "greedy":
            raise GreedyReplayError("A Greedy profile is required")
        check = check_cancelled or _noop
        self.adapter, self.reference, self.limits, self.profile = adapter, reference, limits, profile
        self.parts = {part: Path(index).resolve() for part, index in parts.items()}
        if set(self.parts) != set(reference.parts):
            raise GreedyReplayError("Exactly every selected part is required")
        self.width = width
        self.listing_page = getattr(adapter, "greedy_listing_page", LISTING_FIRST_PAGE)
        if (isinstance(self.listing_page, bool) or not isinstance(self.listing_page, int)
                or not 1 <= self.listing_page <= LISTING_MAX_PAGE):
            raise GreedyReplayError("Greedy listing page size is outside its supported bounds")
        log_dir = Path(log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        # Each index is hashed when its worker loads it and again before every
        # chunk is published (an unchanged file is not read again: hash cache).
        self.index_pins = {part: _hash(index, check) for part, index in self.parts.items()}
        self.identities = {part: _identity(index) for part, index in self.parts.items()}
        engine = adapter.engine
        frontier = frontier or [str(engine.executable("frontier"))]
        argv = [str(tool), "session", "--packed", str(reference.folder), "--nodes", str(Path(nodes).resolve()),
                "--frontier-cwd", str(engine.root), "--log-dir", str(log_dir)]
        for value in frontier:
            argv += ["--frontier", value]
        for part, index in self.parts.items():
            records, residues = reference.part_counts(part)
            argv += ["--part", f"{part}:{records}:{residues}:{index}"]
        argv += list(oracle or [])
        # mpgreedy v11 chooses how it reads the packed proteins (PackReads, native/common/packed_residues.hpp)
        # by the free memory; the checks force one way, "windows" or "pages". The answers are the same.
        if os.environ.get("METAPOOL_PACK_READS"):
            argv += ["--pack-reads", os.environ["METAPOOL_PACK_READS"]]
        argv += ["--db-length", str(reference.total_residues),
                 "--min-length", str(profile.min_length), "--min-score", str(profile.min_score),
                 "--mismatches", str(profile.mismatches), "--max-evalue", repr(profile.max_evalue),
                 "--listing-page", str(self.listing_page), "--width", str(width),
                 "--max-rounds", str(limits.max_rounds), "--max-candidates", str(limits.max_candidates),
                 "--max-match-nodes", str(limits.max_match_nodes),
                 "--max-traversal-depth", str(limits.max_traversal_depth),
                 "--max-response-bytes", str(limits.max_response_bytes),
                 "--max-line-bytes", str(limits.max_line_bytes),
                 "--max-taxonomy-depth", str(reference.limits.max_taxonomy_depth)]
        # mpgreedy ends its part workers one after another at EOF, and Linux takes the mapped index of each
        # back page by page (process.LETTING_GO_SECONDS): a minute for a part, or a finished job would fail
        # at its last step.
        self.session = adapter.runner.open_session(argv, cwd=str(engine.root), stderr=str(log_dir / "mpgreedy.stderr.log"),
                                                   ready=READY, group_memory=True,
                                                   close_seconds=30 + 60 * len(self.parts))
        self.oracle = bool(oracle)
        self.loads = 0 if self.oracle else len(self.parts)  # index loads not yet reported in a chunk summary
        try:
            self.check_indexes(check)
        except BaseException as error:  # the caller never gets the session to close
            self.abort(error)
            raise

    def check_indexes(self, check):
        for part, index in self.parts.items():
            if _identity(index) != self.identities[part] or _hash(index, check) != self.index_pins[part]:
                raise GreedyReplayError("Pinned Greedy index changed")

    def close(self):
        self.session.close()

    def abort(self, error=None):
        self.session.abort(error)

    def run_chunk(self, prepared: GreedyPrepared | NativeInput, destination: str | Path, *,
                  latent_output: str | Path, coverage_output: str | Path,
                  check_cancelled: Callable[[], None] | None = None,
                  key: str | None = None) -> GreedyReplaySummary:
        """One prepared chunk; any failure leaves no published chunk output.

        `prepared` is either the validated preparation (its input is written here) or,
        in Greedy by levels, the input already written and pinned from it.
        """
        check = check_cancelled or _noop
        reference, parts = self.reference, list(self.parts)
        if prepared.profile != self.profile or prepared.limits != self.limits:
            raise GreedyReplayError("Chunk preparation differs from the coordinator profile/limits")
        prepared.verify(reference, check)
        targets = [Path(path).resolve() for path in (destination, latent_output, coverage_output)]
        if any(path.exists() for path in targets) or len(set(targets)) != 3:
            raise FileExistsError("Greedy final/latent output already exists")
        if isinstance(prepared, NativeInput):
            chunk_input = Path(prepared.path)
            objects = prepared.object_list(check)
        else:
            chunk_input = targets[0].parent / "native-input.tsv"
            objects = self._write_input(prepared, chunk_input, check, self.shared_tables)
        key = key or f"c{uuid.uuid4().hex[:12]}"  # oracle: the chunk name of the level files
        request = f"C\t{key}\t{chunk_input}\n".encode("utf-8")
        sink = io.BytesIO()
        self.session.exchange(request, f"Z\t{key}\n".encode("ascii"), sink,
                              max_bytes=self.limits.max_response_bytes, max_line=self.limits.max_line_bytes)
        rows, totals = self._parse(sink.getvalue().decode("ascii"), key, objects)
        prepared.verify(reference, check)
        self.check_indexes(check)
        temporaries = [path.parent / (path.name + "." + uuid.uuid4().hex + ".tmp") for path in targets]
        # written through to the disk by whoever publishes the chunk, before the checkpoint that names them
        # (greedy_jobs.ChunkWork.seal); each was also flushed here, three waits for the disk a chunk
        try:
            with temporaries[0].open("x", encoding="ascii", newline="\n") as output:
                for row in rows:
                    output.write(LocalResult(row["object_id"], row["status"], row["taxid"], row["metric"]).tsv())
            with temporaries[1].open("x", encoding="ascii", newline="\n") as output:
                for row in rows:
                    output.write(json.dumps({name: row[name] for name in (
                        "object_id", "status", "taxid", "metric", "latent_score", "query_length", "bitscore",
                        "evalue", "interval_count")}, sort_keys=True) + "\n")
            with temporaries[2].open("x", encoding="ascii", newline="\n") as output:
                for row in rows:
                    output.write(json.dumps(dict(object_id=row["object_id"], parts=parts, queries=row["queries"],
                                                 part_requests=row["queries"] * len(parts), protocol=PROTOCOL_V3),
                                            sort_keys=True) + "\n")
            check()
            os.replace(temporaries[1], targets[1])
            os.replace(temporaries[2], targets[2])
            os.replace(temporaries[0], targets[0])
        finally:
            for path in temporaries:
                path.unlink(missing_ok=True)
        loads, self.loads = self.loads, 0
        return GreedyReplaySummary(prepared.objects, sum(row["status"] == "C" for row in rows), len(parts),
                                   totals["rounds"], totals["part_requests"], totals["candidates"],
                                   protocol=PROTOCOL_V3, transport="native-levels" if self.oracle else "native-session",
                                   resident_parts=0 if self.oracle else len(parts),
                                   lockstep_objects=min(prepared.objects, self.width), index_loads=loads,
                                   listing_requests=totals["listing_requests"],
                                   listed_occurrences=totals["listed_occurrences"])

    def words(self, chunk_input: str | Path, key: str) -> list[str]:
        """--defer-listing replay of one chunk: the words whose occurrences must be listed."""
        request = f"C\t{key}\t{chunk_input}\n".encode("utf-8")
        sink = io.BytesIO()
        self.session.exchange(request, f"Z\t{key}\n".encode("ascii"), sink,
                              max_bytes=self.limits.max_response_bytes, max_line=self.limits.max_line_bytes)
        lines = sink.getvalue().decode("ascii").splitlines()
        if not lines or lines[-1] != f"Z\t{key}":
            raise GreedyReplayError("Deferred Greedy replay lacks its completion")
        return [line.split("\t")[2] for line in lines if line.startswith("W\t")]

    @staticmethod
    def write_input(prepared: GreedyPrepared, path: str | Path, reference,
                    check: Callable[[], None] = _noop, *, shared_tables: bool = False) -> NativeInput:
        """Write a chunk's input from its validated preparation and pin it there and then.

        After this the preparation can go: `run_chunk` reads the pinned file and checks it
        against the hash taken here, so the bytes mpgreedy reads in the final replay are
        provably the bytes written from the validated preparation. That holds only if the
        preparation is still the validated one while it is read, so it is verified on both
        sides of the writing — the SQLite, Kaiju's preparation behind it and the reference
        — before its provenance is deleted (otherwise a SQLite changed
        after validation would become newly trusted bytes).
        """
        prepared.verify(reference, check)
        objects = NativeCoordinator._write_input(prepared, Path(path), check, shared_tables)
        if len(objects) != prepared.objects:
            raise GreedyReplayError("Chunk input lacks objects of its preparation")
        pinned = NativeInput(Path(path), _hash(Path(path), check), prepared.profile, prepared.objects,
                             prepared.limits, prepared.reference_sha256)
        prepared.verify(reference, check)
        return pinned

    @staticmethod
    def _write_input(prepared, path, check, shared_tables: bool = False):
        """The validated preparation as mpgreedy's chunk input; returns the objects in order.

        With `shared_tables` (mpgreedy v6) each distinct score table is written once
        as a numbered set and objects name it; without, every object carries its own D/S
        rows, which is all an older mpgreedy can read.
        """
        db = sqlite3.connect(f"{prepared.path.as_uri()}?mode=ro", uri=True)
        objects, sets = [], {}
        try:
            with path.open("x", encoding="ascii", newline="\n") as output:
                for ordinal, object_id, query_length in db.execute(
                        "SELECT ordinal,id,query_length FROM objects ORDER BY ordinal").fetchall():
                    check()
                    objects.append((ordinal, object_id, query_length))
                    output.write(f"O\t{ordinal}\t{object_id}\t{query_length or ''}\n")
                    if query_length is None:
                        continue
                    diagonal = dict(db.execute("SELECT aa,value FROM diagonal WHERE object=?", (object_id,)))
                    if set(diagonal) != AMINO_ACIDS:
                        raise GreedyReplayError("Incomplete native score tables")
                    pairs = {aa: [] for aa in ALPHABET}  # one query per object
                    for aa, replacement, value in db.execute(
                            "SELECT aa,replacement,value FROM substitutions WHERE object=? ORDER BY aa,ordering",
                            (object_id,)):
                        pairs[aa].append(f"\t{replacement}:{value}")
                    diagonal_text = "".join(f"\t{diagonal[aa]}" for aa in ALPHABET)
                    if shared_tables:
                        # the tables as one of the chunk's score sets, interned by their
                        # exact ordered text, so objects whose tables differ get different sets.
                        content = (diagonal_text, tuple("".join(pairs[aa]) for aa in ALPHABET))
                        number = sets.get(content)
                        if number is None:
                            number = sets[content] = len(sets)
                            output.write(f"TD\t{number}{diagonal_text}\n")
                            for aa in ALPHABET:
                                output.write(f"TS\t{number}\t{aa}" + "".join(pairs[aa]) + "\n")
                        output.write(f"T\t{object_id}\t{number}\n")
                    else:
                        output.write("D\t" + object_id + diagonal_text + "\n")
                        for aa in ALPHABET:
                            output.write(f"S\t{aa}\t{object_id}" + "".join(pairs[aa]) + "\n")
                    for fragment, score, sequence in db.execute(
                            "SELECT fragment,score,sequence FROM fragments WHERE object=? ORDER BY fragment", (object_id,)):
                        output.write(f"F\t{fragment}\t{score}\t{sequence}\n")
                        for left, right in db.execute("SELECT left_pos,right_pos FROM masks WHERE object=? AND fragment=? "
                                                      "ORDER BY ordering", (object_id, fragment)):
                            output.write(f"M\t{fragment}\t{left}\t{right}\n")
        finally:
            db.close()
        return objects

    def _parse(self, text, key, objects):
        lines = text.splitlines()
        if len(lines) != len(objects) + 2 or lines[-1] != f"Z\t{key}":
            raise GreedyReplayError("Native coordinator answer lacks objects or completion")
        rows = []
        for line, (ordinal, object_id, query_length) in zip(lines, objects):
            fields = line.split("\t")
            if len(fields) != 11 or fields[0] != "R" or fields[1] != str(ordinal) or fields[2] != object_id:
                raise GreedyReplayError("Native coordinator answer is out of object order")
            status, taxid, metric, latent, count, queries = (fields[3], int(fields[4]), int(fields[5]), int(fields[6]),
                                                             int(fields[9]), int(fields[10]))
            bitscore = None if fields[7] == "-" else float(fields[7])
            evalue = None if fields[8] == "-" else float(fields[8])
            if (status not in {"C", "U"} or queries < 1 or latent < 0 or count < 0
                    or status == "U" and (taxid, metric) != (0, 0)
                    or status == "C" and (taxid < 1 or metric != latent or bitscore is None or not count)
                    or query_length is None and (latent, count, bitscore) != (0, 0, None)
                    or (bitscore is None) != (evalue is None)
                    or bitscore is not None and not (math.isfinite(bitscore) and math.isfinite(evalue) and evalue >= 0)):
                raise GreedyReplayError("Native coordinator answer has inconsistent fields")
            rows.append(dict(object_id=object_id, status=status, taxid=taxid, metric=metric, latent_score=latent,
                             query_length=None if query_length is None else float(query_length),
                             bitscore=bitscore, evalue=evalue, interval_count=count, queries=queries))
        fields = lines[-2].split("\t")
        if len(fields) != 7 or fields[:2] != ["T", key]:
            raise GreedyReplayError("Native coordinator answer lacks its counters")
        totals = dict(zip(("rounds", "part_requests", "candidates", "listing_requests", "listed_occurrences"),
                          map(int, fields[2:])))
        if (totals["rounds"] != sum(row["queries"] for row in rows)
                or totals["part_requests"] != totals["rounds"] * len(self.parts)):
            raise GreedyReplayError("Not every Greedy request visited every selected part")
        return rows, totals
