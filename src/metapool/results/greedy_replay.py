"""Bounded, disk-backed replay of the audited Kaiju Greedy frontier protocol.

The native engine supplies preprocessing, SEG, substitution order, local FMI
facts and the final E-value decision. Global queue/seed decisions are replayed
only after every selected part explicitly answers each request. Limits reject
the job; they never select candidates, drop occurrences or truncate a search.
The caller checkpoints only a completely finished bounded input chunk.
"""

from collections import deque
from dataclasses import asdict, dataclass, replace
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid
from typing import Callable, Iterable, Mapping

from metapool.core.models import KaijuProfile
from metapool.database.format import fmi_header
from metapool.engines.kaiju.output import LocalResult
from metapool.results.mem_replay import (
    AMINO_ACIDS, MemReference, ReplayLimits, _connect, _hash, _integer,
    _lineage, _lines, _noop, _quota,
)

PROTOCOL = "kaiju-greedy-frontier-v1"
# Frontier v3: A/B/T answers carry interval rows only; occurrences of a finally
# chosen match are listed by L requests in bounded pages (first page size,
# doubling up to the maximum) and merged across parts in global suffix order.
PROTOCOL_V3 = "kaiju-greedy-frontier-v3"
LISTING_FIRST_PAGE = 64
LISTING_MAX_PAGE = 4096


class GreedyReplayError(ValueError):
    pass


@dataclass(frozen=True)
class GreedyLimits:
    max_line_bytes: int = 2 * 1024 * 1024
    max_fragment_residues: int = 1_000_000  # fixed native worker v1 bound
    max_objects: int = 256
    # Per-chunk search bounds of the native coordinator: they refuse a job, never change an
    # answer, and allocate nothing ahead. Generous: real 2x250
    # bee metagenome reads needed 0.24–0.87 M requests per chunk of 256 pairs on a
    # 275,000-protein test database and one chunk passed 1 M — nr_euk answers more words.
    # They are not RAM bounds (a round costs mpgreedy ~0.5 KB): the job's memory limit stops
    # a chunk that grows too large. The Python reference coordinator stops far earlier, on its
    # own state and protocol quotas (8 GiB each). mpgreedy numbers rounds with a C++ int.
    max_candidates: int = 32_000_000
    max_rounds: int = 64_000_000
    max_match_nodes: int = 64_000_000
    max_traversal_depth: int = 4096
    max_response_bytes: int = 256 * 1024 * 1024
    max_state_bytes: int = 8 * 1024 * 1024 * 1024
    max_protocol_bytes: int = 8 * 1024 * 1024 * 1024

    def __post_init__(self):
        if any(isinstance(v, bool) or not isinstance(v, int) or v < 1 for v in asdict(self).values()):
            raise ValueError("Greedy resource bounds must be positive integers")
        if self.max_fragment_residues > 1_000_000:
            raise ValueError("Greedy frontier v1 accepts at most 1,000,000 residues")
        if self.max_rounds > 2**31 - 1:
            raise ValueError("mpgreedy numbers its requests with a C++ int: at most 2,147,483,647 rounds")


@dataclass(frozen=True)
class GreedyPrepared:
    path: Path
    sha256: str
    profile: KaijuProfile
    objects: int
    limits: GreedyLimits
    reference_sha256: str

    def verify(self, reference: MemReference, check: Callable[[], None] = _noop):
        if reference.sha256 != self.reference_sha256 or _hash(self.path, check) != self.sha256:
            raise GreedyReplayError("Pinned Greedy preparation/reference changed")
        db = sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True)
        try:
            pin = json.loads(db.execute("SELECT value FROM metadata WHERE key='source'").fetchone()[0])
            source = self.path.parent / pin["relative_path"] if "relative_path" in pin else Path(pin["path"])
            if _hash(source, check) != pin["sha256"]:
                raise GreedyReplayError("Native Greedy preparation changed")
        finally:
            db.close()
        reference.verify(check)


@dataclass(frozen=True)
class GreedyReplaySummary:
    objects: int
    classified: int
    parts: int
    request_count: int
    part_request_count: int
    candidates: int
    protocol: str = PROTOCOL
    transport: str = "file-per-request"
    resident_parts: int = 0
    lockstep_objects: int = 1
    index_loads: int = 0
    listing_requests: int = 0
    listed_occurrences: int = 0


def replay_protocol(adapter) -> str:
    """The coordinator protocol an adapter's frontier engine speaks."""
    return PROTOCOL_V3 if getattr(adapter, "frontier_listing", False) is True else PROTOCOL


SESSION_OVERHEAD_MB = 20  # per resident worker, above 1.2 x its index bytes (measured, see below)
# Without every part resident a read's requests (~279 on average) each load
# every part again; beyond this index total that never finishes on real data.
LOCKSTEP_MAX_INDEX_BYTES = 2 * 1024 ** 3

# Measured Kaiju peaks: a 154 MB index peaks at 293 MiB with a 232 MB
# nodes.dmp and 184 MiB with a root-only taxonomy; a 7.5 MB index at 138 / 29 MiB.


def session_memory_mb(index_bytes: int) -> float:
    """One frontier --session worker: its index and tables (no taxonomy)."""
    return index_bytes / 1048576 * 1.2 + SESSION_OVERHEAD_MB


def part_memory_mb(index_bytes: int, nodes_bytes: int) -> float:
    """One ordinary Kaiju process on one part: index, tables and parsed nodes.dmp."""
    return index_bytes / 1048576 * 1.2 + nodes_bytes / 1048576 * 0.6 + 32


def coordinator_memory_mb(nodes_bytes: int) -> float:
    """mpgreedy or mpmem beside the engines: its parsed nodes.dmp and chunk state.
    Measured (222 MiB nodes.dmp): mpgreedy 359 MiB of
    private memory, mpmem 158 MiB; mapped protein files are not counted."""
    return nodes_bytes / 1048576 * 1.6 + 32


def minimum_memory_mb(index_bytes: int, nodes_bytes: int) -> float:
    """The smallest limit a job on parts of this size is accepted with: one part's
    Kaiju plus the coordinator that merges the previous part meanwhile."""
    return part_memory_mb(index_bytes, nodes_bytes) + coordinator_memory_mb(nodes_bytes)


def all_parts_memory_mb(index_sizes, nodes_bytes: int) -> float:
    """Greedy over all parts: one session per part plus the mpgreedy coordinator
    (measured; it was counted like a Kaiju taxonomy before, 0.6 × nodes.dmp)."""
    return sum(session_memory_mb(size) for size in index_sizes) + coordinator_memory_mb(nodes_bytes)
PROGRESS_INTERVAL = 0.5  # seconds between progress messages
PIPELINE_OBJECTS = 256  # objects whose requests are in flight together (all parts resident)


def _byte_lines(data: bytes, limit: int):
    """(line number, line) of an in-memory answer, with the same bounds as _lines."""
    start = 0
    for number in range(1, 1 << 63):
        if start >= len(data):
            return
        end = data.find(b"\n", start)
        if end < 0:
            raise GreedyReplayError(f"answer line {number}: truncated final line")
        if end + 1 - start > limit:
            raise GreedyReplayError(f"answer line {number}: line exceeds the supported bound")
        yield number, data[start:end + 1]
        start = end + 1


@dataclass
class _Ask:
    """One registered request of one object, answered by every part before use."""
    object_id: str
    kind: str
    number: int
    key: str
    sequence: str
    offset: int | None
    request: Path | bytes  # bytes: in-memory session request (no protocol file)
    request_hash: str
    count: int | None = None  # L: page size
    previous: dict | None = None  # L: per part, the last listed key of this listing


def _identity(path):
    status = os.stat(path)
    return status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns


def _bound_state(path, limits):
    _quota(path, ReplayLimits(max_state_bytes=limits.max_state_bytes))


def _signed(value, label):
    digits = value[1:] if value[:1] == "-" else value
    if not (digits.isascii() and digits.isdigit()):  # same as -?[0-9]+, without a regex per field
        raise GreedyReplayError("Invalid " + label)
    value = int(value)
    if not -0x80000000 <= value <= 0x7fffffff:
        raise GreedyReplayError("Unsupported " + label)
    return value


def prepare_greedy(preparation_file: str | Path, expected_ids: Iterable[str],
                   state_path: str | Path, profile: KaijuProfile, reference: MemReference, *,
                   limits: GreedyLimits = GreedyLimits(),
                   check_cancelled: Callable[[], None] | None = None) -> GreedyPrepared:
    """Stream one native -P chunk into an immutable SQLite preparation."""
    if profile.mode != "greedy":
        raise GreedyReplayError("A Greedy profile is required")
    check, state = check_cancelled or _noop, Path(state_path).resolve()
    reference.verify(check)
    source = Path(preparation_file).resolve()
    source_hash = _hash(source, check)
    db = _connect(state)
    # A chunk preparation is rebuilt from scratch after any failure: no syncs.
    db.execute("PRAGMA journal_mode=MEMORY")
    db.execute("PRAGMA synchronous=OFF")
    try:
        db.executescript("""
          CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);
          CREATE TABLE objects(id TEXT PRIMARY KEY,ordinal INTEGER UNIQUE NOT NULL,
            query_length TEXT,terminal INTEGER NOT NULL DEFAULT 0,fragments INTEGER NOT NULL DEFAULT 0);
          CREATE TABLE diagonal(object TEXT,aa TEXT,value INTEGER,PRIMARY KEY(object,aa));
          CREATE TABLE substitutions(object TEXT,aa TEXT,ordering INTEGER,replacement TEXT,value INTEGER,
            PRIMARY KEY(object,aa,ordering));  -- each row's 19 replacements are checked distinct below
          CREATE TABLE fragments(object TEXT,fragment INTEGER,score INTEGER,sequence TEXT,
            PRIMARY KEY(object,fragment));
          CREATE TABLE masks(object TEXT,fragment INTEGER,ordering INTEGER,left_pos INTEGER,right_pos INTEGER,
            PRIMARY KEY(object,fragment,ordering));
        """)
        count = 0
        for count, object_id in enumerate(expected_ids, 1):
            check()
            if (count > limits.max_objects or not isinstance(object_id, str)
                    or not re.fullmatch(r"[\x21-\x7e]{1,255}", object_id)
                    or any(c in object_id for c in " /\t")):
                raise GreedyReplayError("Chunk object count/ID exceeds supported bounds")
            try:
                db.execute("INSERT INTO objects(id,ordinal) VALUES (?,?)", (object_id, count))
            except sqlite3.IntegrityError as error:
                raise GreedyReplayError("Repeated expected read/read-pair ID") from error
        if not count:
            raise GreedyReplayError("Empty input chunk cannot be completed")
        # The objects table mirrored in memory (a chunk has at most max_objects
        # objects): no SELECT per preparation row. Every row is still written, each
        # table's rows in the same order. For speed (this was about 38 % of a Greedy
        # job) the rows go in batches; an object's query length, terminal and fragment
        # count are written once at the end; the score rows Kaiju repeats for every
        # object (D and B, the same BLOSUM62 tables) are parsed and checked once per
        # distinct text. A repeated D or B row is refused here, as the tables' primary
        # keys refused it before.
        mirror = {object_id: [None, 0, 0] for (object_id,) in db.execute("SELECT id FROM objects")}
        diagonals, fragment_rows, last_masks, substituted = {}, {}, {}, {}
        diagonal_values, substitution_rows = {}, {}  # text -> parsed and checked
        pending = {"diagonal": [], "substitutions": [], "fragments": [], "masks": []}
        statements = {"diagonal": "INSERT INTO diagonal VALUES (?,?,?)",
                      "substitutions": "INSERT INTO substitutions VALUES (?,?,?,?,?)",
                      "fragments": "INSERT INTO fragments VALUES (?,?,?,?)",
                      "masks": "INSERT INTO masks VALUES (?,?,?,?,?)"}
        queued = [0]

        def flush():
            for table, rows in pending.items():
                if rows:
                    db.executemany(statements[table], rows)
                    rows.clear()
            queued[0] = 0
            _bound_state(state, limits)

        for number, raw in _lines(source, limits.max_line_bytes, compressed=True):
            if number % 64 == 0:
                check()
            try:
                fields = raw.decode("ascii").rstrip("\r\n").split("\t")
                if len(fields) < 2:
                    raise GreedyReplayError("Malformed native preparation row")
                kind, object_id = fields[:2]
                obj = mirror.get(object_id)
                if obj is None or obj[1]:
                    raise GreedyReplayError("Unknown object or rows after native preparation completion")
                if kind == "U":
                    if fields != ["U", object_id, "0"]:
                        raise GreedyReplayError("Malformed preparation terminal")
                    obj[1] = 1
                elif kind == "Q":
                    if len(fields) != 3 or obj[0] is not None or obj[2]:
                        raise GreedyReplayError("Duplicate/malformed query length")
                    value = float(fields[2])
                    if not math.isfinite(value) or value <= 0:
                        raise GreedyReplayError("Invalid native query length")
                    obj[0] = fields[2]
                elif kind == "D":
                    if len(fields) != 4 or obj[0] is None or fields[2] not in AMINO_ACIDS or obj[2]:
                        raise GreedyReplayError("Malformed native diagonal")
                    diagonal = diagonals.setdefault(object_id, {})
                    if fields[2] in diagonal:
                        raise GreedyReplayError("UNIQUE constraint failed: diagonal.object, diagonal.aa")
                    value = diagonal_values.get(fields[3])
                    if value is None:
                        value = diagonal_values[fields[3]] = _signed(fields[3], "diagonal")
                    pending["diagonal"].append((object_id, fields[2], value))
                    queued[0] += 1
                    diagonal[fields[2]] = value
                elif kind == "B":
                    if len(fields) != 22 or obj[0] is None or fields[2] not in AMINO_ACIDS or obj[2]:
                        raise GreedyReplayError("Malformed native substitutions")
                    done = substituted.setdefault(object_id, set())
                    if fields[2] in done:
                        raise GreedyReplayError("UNIQUE constraint failed: substitutions.object, substitutions.aa, "
                                                "substitutions.ordering")
                    text = tuple(fields[2:])
                    values = substitution_rows.get(text)
                    if values is None:
                        values = []
                        for pair in fields[3:]:
                            aa, value = pair.split(":")
                            values.append((aa, _signed(value, "substitution score")))
                        if ({aa for aa, _ in values} != AMINO_ACIDS - {fields[2]}
                                or [value for _, value in values] != sorted((value for _, value in values), reverse=True)):
                            raise GreedyReplayError("Native substitution alphabet/order differs")
                        substitution_rows[text] = values
                    done.add(fields[2])
                    pending["substitutions"].extend((object_id, fields[2], order, replacement, value)
                                                    for order, (replacement, value) in enumerate(values))
                    queued[0] += len(values)
                elif kind == "F":
                    if len(fields) != 5 or obj[0] is None or _integer(fields[2], "fragment ordinal") != obj[2]:
                        raise GreedyReplayError("Malformed/sequential native fragment")
                    value, sequence = _integer(fields[3], "fragment score"), fields[4]
                    if (not profile.min_length <= len(sequence) <= limits.max_fragment_residues
                            or value < profile.min_score or any(aa not in AMINO_ACIDS for aa in sequence)):
                        raise GreedyReplayError("Native fragment outside selected profile or resource bounds")
                    diagonal = diagonals.get(object_id, {})
                    if set(diagonal) != AMINO_ACIDS or sum(diagonal[aa] for aa in sequence) != value:
                        raise GreedyReplayError("Native fragment score differs from native diagonal")
                    prior = fragment_rows.get((object_id, obj[2] - 1))
                    if prior is not None and prior[0] < value:
                        raise GreedyReplayError("Native parent queue order differs")
                    pending["fragments"].append((object_id, obj[2], value, sequence))
                    queued[0] += 1
                    fragment_rows[(object_id, obj[2])] = (value, len(sequence))
                    obj[2] += 1
                elif kind == "M":
                    if len(fields) != 5 or not profile.seg_filter:
                        raise GreedyReplayError("Malformed/unselected SEG mask")
                    fragment, left, right = (_integer(v, "SEG region") for v in fields[2:])
                    row = fragment_rows.get((object_id, fragment))
                    last = last_masks.get((object_id, fragment))
                    # two SEG regions of one fragment may OVERLAP, so only the ends
                    # rising is required here. s_MergeSegs() in NCBI's blast_seg.c merges
                    # a region only with its neighbour in SEG's own list, and misses the
                    # rest: about one fragment in three million comes back with a pair like
                    # [133,155] [155,165]. Kaiju keeps such a pair. In getNextFragment()
                    # the piece before the second region is left-start residues long, that
                    # subtraction underflows size_t, and calcScore's bound start+len wraps
                    # back to left, so its loop does not run, the score is 0, and the piece
                    # is dropped (min_score >= 1). The replay below (sequence[start:left])
                    # and mpgreedy's slice() both give the same empty piece, so an overlap
                    # is reproduced, not refused. Both ends do still rise, and no region
                    # falls outside its fragment: 0 of 17,270,237 regions over 12 million
                    # fragments of SEG's own code did otherwise, while 4 pairs shared
                    # residues.
                    if (row is None or fragment != obj[2] - 1 or not 0 <= left <= right < row[1]
                            or last is not None and (left <= last[1] or right <= last[2])):
                        raise GreedyReplayError("Invalid SEG mask ordinal/order")
                    ordering = 0 if last is None else last[0] + 1
                    pending["masks"].append((object_id, fragment, ordering, left, right))
                    queued[0] += 1
                    last_masks[(object_id, fragment)] = (ordering, left, right)
                else:
                    raise GreedyReplayError("Unsupported native Greedy preparation row")
            except (ValueError, UnicodeError, IndexError, sqlite3.IntegrityError) as error:
                raise GreedyReplayError(f"{source}:{number}: {error}") from error
            if queued[0] >= 100_000:
                try:
                    flush()
                except sqlite3.IntegrityError as error:
                    raise GreedyReplayError(f"{source}:{number}: {error}") from error
            if number % 64 == 0:
                _bound_state(state, limits)
        try:
            flush()
        except sqlite3.IntegrityError as error:
            raise GreedyReplayError(f"{source}: {error}") from error
        db.executemany("UPDATE objects SET query_length=?,terminal=?,fragments=? WHERE id=?",
                       [(query_length, terminal, fragments, object_id)
                        for object_id, (query_length, terminal, fragments) in mirror.items()])
        for object_id, (query_length, terminal, _) in mirror.items():
            if not terminal:
                raise GreedyReplayError("Missing native preparation terminal for every expected object")
            diagonal_count = len(diagonals.get(object_id, ()))
            substitution_count = 19 * len(substituted.get(object_id, ()))
            if query_length is not None and (diagonal_count != 20 or substitution_count != 380):
                raise GreedyReplayError("Incomplete native score tables")
            if query_length is None and (diagonal_count or substitution_count):
                raise GreedyReplayError("Score tables without native query length")
        source_pin = {"path": str(source), "sha256": source_hash}
        if source.is_relative_to(state.parent):
            source_pin["relative_path"] = source.relative_to(state.parent).as_posix()
        db.execute("INSERT INTO metadata VALUES ('source',?)", (json.dumps(source_pin),))
        db.execute("INSERT INTO metadata VALUES ('profile',?)", (json.dumps(asdict(profile), sort_keys=True),))
        db.commit()
        _bound_state(state, limits)
        reference.verify(check)
        if _hash(source, check) != source_hash:
            raise GreedyReplayError("Native preparation changed during validation")
    finally:
        db.close()
    return GreedyPrepared(state, _hash(state, check), profile, count, limits, reference.sha256)


class _Replay:
    def __init__(self, prepared, reference, parts, adapter, state, check, progress):
        self.prepared, self.reference, self.parts, self.adapter = prepared, reference, parts, adapter
        self.limits, self.state, self.check, self.progress = prepared.limits, state, check, progress
        self.rounds = self.part_requests = self.candidates = self.protocol_bytes = self.match_nodes = 0
        self.folder = state.parent / (state.name + ".frontier")
        self.folder.mkdir(exist_ok=False)
        self.index_pins = {part: _hash(index, check) for part, index in parts.items()}
        self.sessions, self.index_identity = {}, {}
        self.index_loads = 0
        self.progress_at = -math.inf
        self.bwt_lengths = {}
        self.transport = "session" if getattr(adapter, "frontier_sessions", False) is True else "file-per-request"
        self.listing = replay_protocol(adapter) == PROTOCOL_V3
        self.listing_page = getattr(adapter, "greedy_listing_page", LISTING_FIRST_PAGE)
        if (isinstance(self.listing_page, bool) or not isinstance(self.listing_page, int)
                or not 1 <= self.listing_page <= LISTING_MAX_PAGE):
            raise GreedyReplayError("Greedy listing page size is outside its supported bounds")
        self.listing_requests = self.listed_occurrences = 0
        # Session answers stay in memory (no file per request); files are kept only
        # when asked (protocol comparisons) or for one-shot workers, which need them.
        self.keep_protocol = (getattr(adapter, "greedy_keep_protocol", False) is True
                              or self.transport != "session")
        self.db = _connect(state)
        self.db.execute("ATTACH DATABASE ? AS prep", (str(prepared.path),))
        self.db.execute("PRAGMA prep.cache_size=-4096")
        # Proteins are read from the packed reference (mmap), never copied into SQLite.
        self.taxonomy = reference.taxonomy()
        for part, index in parts.items():
            expected = reference.part_counts(part)
            try:
                actual = fmi_header(index, adapter.engine.index_format)
            except Exception:
                self.db.close()
                self.taxonomy.close()
                raise
            if actual != {"record_count": expected[0], "protein_residues": expected[1]}:
                self.db.close()
                self.taxonomy.close()
                raise GreedyReplayError("Pinned index header disagrees with its ordinal protein reference")
        self.db.executescript("""
          CREATE TABLE requests(round INTEGER PRIMARY KEY,object TEXT,kind TEXT,sequence TEXT,offset INTEGER,
            request_path TEXT,request_sha256 TEXT);
          CREATE TABLE part_answers(round INTEGER,part TEXT,response_path TEXT,response_sha256 TEXT,
            PRIMARY KEY(round,part));
          CREATE TABLE endpoints(round INTEGER,part TEXT,endpoint INTEGER,start INTEGER,length INTEGER,
            begin INTEGER,stop INTEGER,seen INTEGER DEFAULT 0,last_record INTEGER,last_position INTEGER,
            last_local INTEGER,PRIMARY KEY(round,part,endpoint));
          CREATE TABLE occurrences(round INTEGER,part TEXT,endpoint INTEGER,record INTEGER,position INTEGER,
            local INTEGER,PRIMARY KEY(round,part,endpoint,record,position));
          CREATE INDEX merge_endpoints ON endpoints(round,endpoint,length);
          CREATE TABLE native_evalues(round INTEGER,part TEXT,bitscore REAL,evalue REAL,decision TEXT,
            PRIMARY KEY(round,part));
          CREATE TABLE acknowledgements(round INTEGER,part TEXT,PRIMARY KEY(round,part));
          CREATE TABLE queue(id INTEGER PRIMARY KEY AUTOINCREMENT,object TEXT,priority INTEGER,sequence TEXT,
            num_mm INTEGER,diff INTEGER,last_mm INTEGER,matchlen INTEGER,checked INTEGER,fragment INTEGER);
          CREATE INDEX next_candidate ON queue(object,priority DESC,id);
          CREATE TABLE matches(id INTEGER PRIMARY KEY AUTOINCREMENT,round INTEGER,endpoint INTEGER,
            start INTEGER,length INTEGER,samelen INTEGER,next_match INTEGER);
          CREATE TABLE chosen(ordering INTEGER PRIMARY KEY AUTOINCREMENT,object TEXT,match_id INTEGER);
          CREATE TABLE trace(ordering INTEGER PRIMARY KEY AUTOINCREMENT,object TEXT,event TEXT,payload TEXT);
          CREATE TABLE answers(ordinal INTEGER PRIMARY KEY,object TEXT,status TEXT,taxid INTEGER,metric INTEGER,
            latent_score INTEGER,query_length REAL,bitscore REAL,evalue REAL,interval_count INTEGER);
        """)

    def open_sessions(self):
        """Keep part indexes loaded across requests, within the memory budget.

        Only the transport changes: every request still goes to every part in
        the selected order, and each answer is the same v1 response file. Parts
        are made resident as an ordered prefix while their index bytes fit the
        runner's memory budget; the remaining parts load per request as in v1.
        """
        if self.transport != "session":
            return
        budget = getattr(self.adapter, "greedy_resident_budget_mb", None)
        if budget is None:
            budget = getattr(getattr(self.adapter, "runner", None), "memory_limit_mb", None)
        planned = 0.0
        for part, index in self.parts.items():
            self.check()
            need = session_memory_mb(index.stat().st_size)
            if budget is not None and planned + need > budget:
                break
            self.sessions[part] = self.load(part, index, "resident")
            planned += need

    def load(self, part, index, label):
        """Open one session on a pinned part index (hash before and after loading)."""
        if _hash(index, self.check) != self.index_pins[part]:
            raise GreedyReplayError("Pinned Greedy index changed")
        identity = _identity(index)
        session = self.adapter.open_frontier_session(
            index=index, log_prefix=self.folder / f"session.{label}.{self.index_loads:06d}.{part}")
        self.index_loads += 1
        if _identity(index) != identity or _hash(index, self.check) != self.index_pins[part]:
            session.abort(GreedyReplayError("index changed while loading"))
            raise GreedyReplayError("Pinned Greedy index changed while its session loaded it")
        self.index_identity[part] = identity
        return session

    def close_sessions(self, error=None):
        sessions, self.sessions = self.sessions, {}
        failure = None
        for session in sessions.values():
            try:
                if error is None and failure is None:
                    session.close()
                else:
                    session.abort(error or failure)
            except BaseException as caught:
                failure = failure or caught
        if failure is not None and error is None:
            raise failure

    def quota(self):
        # The state file size is sampled every 64th call (three stat calls each);
        # between samples the database grows by kilobytes, far below the limit.
        self.quota_calls = getattr(self, "quota_calls", -1) + 1
        if self.quota_calls % 64 == 0:
            _bound_state(self.state, self.limits)
        if self.protocol_bytes > self.limits.max_protocol_bytes:
            raise GreedyReplayError("Greedy protocol disk limit exceeded; no observations were truncated")

    def event(self, object_id, event, **payload):
        self.db.execute("INSERT INTO trace(object,event,payload) VALUES (?,?,?)", (object_id, event, json.dumps(payload)))

    def request(self, object_id, kind, sequence, offset=None, *, query_length=None, db_length=None, threshold=None,
                count=None, previous=None):
        """Register and pin one request file; every part must answer it next."""
        self.check()
        if self.rounds >= self.limits.max_rounds:
            raise GreedyReplayError("Greedy request limit exceeded; search was not truncated")
        number = self.rounds
        self.rounds += 1
        key = f"q{number:08d}"
        fields = [kind, key, sequence]
        if kind == "T":
            fields.append(str(offset))
        elif kind == "L":
            fields += [str(offset), str(count)]
            self.listing_requests += 1
        elif kind == "V":
            fields += [query_length, str(db_length), repr(threshold)]
        line = ("\t".join(fields) + "\n").encode("ascii")
        if self.keep_protocol:
            request = self.folder / f"{number:08d}.requests.tsv"
            request.write_bytes(line)
            request_hash, stored = _hash(request, self.check), request.relative_to(self.state.parent).as_posix()
        else:
            request, request_hash, stored = line, hashlib.sha256(line).hexdigest(), ""
        self.protocol_bytes += len(line)
        self.db.execute("INSERT INTO requests VALUES (?,?,?,?,?,?,?)",
                        (number, object_id, kind, sequence, offset, stored, request_hash))
        return _Ask(object_id, kind, number, key, sequence, offset, request, request_hash, count, previous)

    def check_part(self, ask, part, session):
        """Before a part answers: cancellation, the pinned index, progress."""
        self.check()
        index = self.parts[part]
        # A loaded index was hashed when its session opened; its file identity
        # is re-checked here and its hash again before publication.
        if (_identity(index) != self.index_identity[part] if session is not None
                else _hash(index, self.check) != self.index_pins[part]):
            raise GreedyReplayError("Pinned Greedy index changed")
        if time.monotonic() - self.progress_at >= PROGRESS_INTERVAL:
            # Each message is a durable job-state write; at most ~2 per second.
            self.progress(f"Greedy: query {ask.number + 1}, part {part}")
            self.progress_at = time.monotonic()

    def accept_answer(self, ask, part, data: bytes):
        """Validate and record one in-memory part answer."""
        number = ask.number
        if len(data) > self.limits.max_response_bytes:
            raise GreedyReplayError("Native Greedy response exceeds explicit byte limit; no truncation")
        try:
            self.ingest(number, part, data, ask)
        except BaseException:
            # Keep the failing exchange as diagnostic evidence.
            (self.folder / f"{number:08d}.requests.tsv").write_bytes(ask.request)
            (self.folder / f"{number:08d}.{part}.response.tsv").write_bytes(data)
            raise
        self.db.execute("INSERT INTO part_answers VALUES (?,?,?,?)",
                        (number, part, "", hashlib.sha256(data).hexdigest()))
        self.protocol_bytes += len(data)
        self.part_requests += 1
        self.quota()

    def answer_part(self, ask, part, session):
        """One explicit answer of one part to one request (session or one-shot worker)."""
        self.check_part(ask, part, session)
        index, number = self.parts[part], ask.number
        response = self.folder / f"{number:08d}.{part}.response.tsv"
        if isinstance(ask.request, bytes) and session is None:
            # A one-shot worker (part not resident) reads a request file.
            request_file = self.folder / f"{number:08d}.requests.tsv"
            if not request_file.exists():
                request_file.write_bytes(ask.request)
            ask = replace(ask, request=request_file)
        if isinstance(ask.request, bytes):
            self.accept_answer(ask, part, session.answer(ask.request, max_bytes=self.limits.max_response_bytes,
                                                         max_line=self.limits.max_line_bytes))
            return
        if session is not None:
            session.run(requests=ask.request, response=response, max_bytes=self.limits.max_response_bytes,
                        max_line=self.limits.max_line_bytes)
        else:
            self.adapter.run_frontier(index=index, requests=ask.request, response=response,
                                      log_prefix=self.folder / f"{number:08d}.{part}")
        if _hash(ask.request, self.check) != ask.request_hash:
            raise GreedyReplayError("Pinned Greedy request changed")
        if response.stat().st_size > self.limits.max_response_bytes:
            raise GreedyReplayError("Native Greedy response exceeds explicit byte limit; no truncation")
        response_hash = _hash(response, self.check)
        self.ingest(number, part, response, ask)
        if _hash(response, self.check) != response_hash:
            raise GreedyReplayError("Native Greedy response changed during validation")
        self.db.execute("INSERT INTO part_answers VALUES (?,?,?,?)",
                        (number, part, response.relative_to(self.state.parent).as_posix(), response_hash))
        self.protocol_bytes += response.stat().st_size
        self.part_requests += 1
        # No per-answer commit: an unfinished chunk is always restarted
        # from scratch, so durability is needed only per finished object.
        self.quota()

    def finish(self, ask):
        """Only after EVERY part answered: the value the object's next decision may use."""
        number = ask.number
        if self.db.execute("SELECT count(*) FROM part_answers WHERE round=?", (number,)).fetchone()[0] != len(self.parts):
            raise GreedyReplayError("Every selected part must explicitly answer every Greedy request")
        if ask.kind == "V":
            values = self.db.execute("SELECT bitscore,evalue,decision FROM native_evalues WHERE round=?", (number,)).fetchall()
            if len(values) != len(self.parts) or any(row != values[0] for row in values):
                raise GreedyReplayError("Native E-value answers differ between parts")
            return number, values[0]
        return number, None

    def run_objects(self, rows, width, done):
        """Drive object searches; each request visits every part before its object continues.

        width=1 is the original order (one object at a time; identical request
        numbering and files). With width>1 ("lockstep") up to `width` independent
        objects each contribute their next request to one batch, and the batch
        is sent through the parts one part at a time. Within every object the
        request sequence and every decision stay exactly the same; only objects
        are interleaved. A part that is not resident is loaded once per batch.
        """
        pending, active = deque(rows), []

        def advance(entry, value):
            try:
                entry[2] = entry[1].send(value)
            except StopIteration as stop:
                done(entry[0], *stop.value)
                return False
            return True

        while pending or active:
            self.check()
            while pending and len(active) < width:
                ordinal, object_id, query_length = pending.popleft()
                entry = [ordinal, self.object(object_id, query_length), None]
                if advance(entry, None):
                    active.append(entry)
            if not active:
                continue
            batch = [entry[2] for entry in active]
            sessions = [self.sessions.get(part) for part in self.parts]
            if (len(batch) > 1 and all(isinstance(ask.request, bytes) for ask in batch)
                    and all(hasattr(session, "send_many") for session in sessions)):
                # Pipelined: every part gets the whole batch in one write and the
                # parts compute in parallel; answers are read and recorded in exactly
                # the order of the loop below (part by part, request by request).
                for part, session in zip(self.parts, sessions):
                    self.check_part(batch[0], part, session)
                    session.send_many([ask.request for ask in batch])
                for part, session in zip(self.parts, sessions):
                    for ask in batch:
                        self.accept_answer(ask, part, session.receive(
                            ask.request, max_bytes=self.limits.max_response_bytes, max_line=self.limits.max_line_bytes))
                active = [entry for entry in active if advance(entry, self.finish(entry[2]))]
                continue
            for part in self.parts:
                session = self.sessions.get(part)
                transient = None
                if session is None and self.transport == "session" and width > 1:
                    transient = session = self.load(part, self.parts[part], "batch")
                try:
                    for ask in batch:
                        self.answer_part(ask, part, session)
                    if transient is not None:
                        transient.close()
                except BaseException as error:
                    if transient is not None:  # no-op if it already closed
                        transient.abort(error)
                    raise
            active = [entry for entry in active if advance(entry, self.finish(entry[2]))]

    def ingest(self, number, part, path, ask):
        """Parse one part's answer: a response file, or the same bytes in memory."""
        kind, key, sequence, offset = ask.kind, ask.key, ask.sequence, ask.offset
        lines = (_byte_lines(path, self.limits.max_line_bytes) if isinstance(path, bytes)
                 else _lines(path, self.limits.max_line_bytes))
        if isinstance(path, bytes):
            path = f"{number:08d}.{part}.response"  # label for error messages
        db, complete, terminal, next_endpoint = self.db, False, False, len(sequence) - 1
        if part not in self.bwt_lengths:
            records, residues = self.reference.part_counts(part)
            self.bwt_lengths[part] = residues + records
        bwt_length = self.bwt_lengths[part]
        current_endpoint = None
        # The open endpoint's row, tracked here and written once when it closes
        # (same final seen/last_record/last_position values and the same checks
        # as one UPDATE per suffix): start, length, seen, expected, last record,
        # last position, (suffix, local ordinal) of the previous occurrence.
        current = None

        def endpoint_complete():
            if current_endpoint is not None:
                if current[2] != current[3]:
                    raise GreedyReplayError("Incomplete native suffix interval")
                if current[2]:
                    db.execute("UPDATE endpoints SET seen=?,last_record=?,last_position=?,last_local=? "
                               "WHERE round=? AND part=? AND endpoint=?",
                               (current[2], current[4], current[5], current[7], number, part, current_endpoint))
                if kind == "L":
                    ask.previous[part] = current[6]

        for line_number, raw in lines:
            self.check()
            try:
                fields = raw.decode("ascii").rstrip("\r\n").split("\t")
                if len(fields) < 2 or fields[1] != key or terminal:
                    raise GreedyReplayError("Unknown response or rows after native completion")
                row_kind = fields[0]
                if row_kind == "Z":
                    if len(fields) != 2:
                        raise GreedyReplayError("Malformed native completion")
                    endpoint_complete()
                    terminal = True
                elif row_kind == "N":
                    if kind != "N" or fields != ["N", key] or complete:
                        raise GreedyReplayError("Malformed/repeated object acknowledgement")
                    db.execute("INSERT INTO acknowledgements VALUES (?,?)", (number, part))
                    complete = True
                elif row_kind == "V":
                    if kind != "V" or len(fields) != 5 or complete or fields[4] not in {"accept", "reject"}:
                        raise GreedyReplayError("Malformed/repeated native E-value result")
                    bitscore, evalue = float(fields[2]), float(fields[3])
                    if not math.isfinite(bitscore) or not math.isfinite(evalue) or evalue < 0:
                        raise GreedyReplayError("Invalid native E-value")
                    db.execute("INSERT INTO native_evalues VALUES (?,?,?,?,?)", (number, part, bitscore, evalue, fields[4]))
                    complete = True
                elif row_kind == "E":
                    if kind not in {"A", "B", "T", "L"} or len(fields) != 7:
                        raise GreedyReplayError("Malformed native endpoint")
                    endpoint_complete()
                    endpoint, start, length, begin, stop = (_integer(v, "frontier endpoint") for v in fields[2:])
                    if (endpoint != next_endpoint or start + length != endpoint + 1 or start > endpoint + 1
                            or not 0 <= begin <= stop <= bwt_length or length == 0 and begin != stop):
                        raise GreedyReplayError("Invalid/nonsequential native endpoint or interval")
                    if kind == "A" and not length:
                        raise GreedyReplayError("Stock exhaustive endpoint has positive nominal length")
                    if (kind in {"B", "L"} and length not in {0, len(sequence)}
                            or kind == "T" and length and length < offset):
                        raise GreedyReplayError("Native seed offset/length differs")
                    db.execute("INSERT INTO endpoints(round,part,endpoint,start,length,begin,stop) VALUES (?,?,?,?,?,?,?)",
                               (number, part, endpoint, start, length, begin, stop))
                    current_endpoint = endpoint
                    # Rows the answer must list: every occurrence (v1/v2), none
                    # (v3 A/B/T), or exactly the requested page of the word (L).
                    rows = stop - begin
                    if kind == "L":
                        rows = max(0, min(ask.count, rows - offset))
                    elif self.listing:
                        rows = 0
                    current = [start, length, 0, rows, None, None,
                               ask.previous.get(part) if kind == "L" else None, None]
                    next_endpoint = next_endpoint - 1 if kind == "A" else -1
                elif row_kind == "S":
                    if kind not in {"A", "B", "T", "L"} or len(fields) != 6:
                        raise GreedyReplayError("Malformed native suffix occurrence")
                    endpoint, local, position = (_integer(v, "frontier suffix") for v in fields[2:5])
                    if endpoint != current_endpoint:
                        raise GreedyReplayError("Suffix outside its current native interval")
                    ep = current
                    try:
                        ordinal, token, residues, _ = self.reference.record(part, local)
                        suffix = self.reference.text(part, local, position)
                    except OSError:             # the part's files could not be opened: its own words
                        raise
                    except Exception as error:  # outside the packed part
                        raise GreedyReplayError("Suffix ordinal/header/content differs from prepared provenance") from error
                    if (ep[2] >= ep[3] or fields[5] != token or position + ep[1] > residues
                            or suffix[:ep[1]] != sequence[ep[0]:endpoint + 1].encode("ascii")):
                        raise GreedyReplayError("Suffix ordinal/header/content differs from prepared provenance")
                    # The previous occurrence's (suffix from its position, local ordinal).
                    if ep[6] is not None and (suffix, local) < ep[6]:
                        raise GreedyReplayError("Native local suffix stream is outside stock order")
                    db.execute("INSERT INTO occurrences VALUES (?,?,?,?,?,?)", (number, part, endpoint, ordinal, position, local))
                    ep[2] += 1
                    ep[4], ep[5], ep[6], ep[7] = ordinal, position, (suffix, local), local
                    if kind == "L":
                        self.listed_occurrences += 1
                else:
                    raise GreedyReplayError("Unsupported native Greedy response row")
            except (ValueError, UnicodeError, IndexError, sqlite3.IntegrityError) as error:
                raise GreedyReplayError(f"{path}:{line_number}: {error}") from error
            if line_number % 64 == 0:
                self.quota()
        if not terminal or kind in {"N", "V"} and not complete or kind in {"A", "B", "T", "L"} and next_endpoint != -1:
            raise GreedyReplayError("Missing explicit native response/endpoint/completion")

    def interval(self, number, endpoint):
        row = self.db.execute("SELECT max(length),count(*) FROM endpoints WHERE round=? AND endpoint=?", (number, endpoint)).fetchone()
        if row[1] != len(self.parts):
            raise GreedyReplayError("A global endpoint lacks a selected part")
        return endpoint - row[0] + 1, row[0]

    def node(self, number, endpoint, start, length):
        if self.match_nodes >= self.limits.max_match_nodes:
            raise GreedyReplayError("Greedy match-node limit exceeded; no intervals were dropped")
        self.match_nodes += 1
        return self.db.execute("INSERT INTO matches(round,endpoint,start,length) VALUES (?,?,?,?)", (number, endpoint, start, length)).lastrowid

    def match(self, node):
        return self.db.execute("SELECT round,endpoint,start,length,samelen,next_match FROM matches WHERE id=?", (node,)).fetchone()

    def insert(self, base, new):
        length = self.match(new)[3]
        if base is None:
            return new
        if self.match(base)[3] < length:
            self.db.execute("UPDATE matches SET next_match=? WHERE id=?", (base, new))
            return new
        current = base
        while True:
            row = self.match(current)
            if row[5] is not None and self.match(row[5])[3] >= length:
                current = row[5]
            else:
                break
        if row[3] == length:
            self.db.execute("UPDATE matches SET samelen=? WHERE id=?", (row[4], new))
            self.db.execute("UPDATE matches SET samelen=? WHERE id=?", (new, current))
        else:
            self.db.execute("UPDATE matches SET next_match=? WHERE id=?", (row[5], new))
            self.db.execute("UPDATE matches SET next_match=? WHERE id=?", (new, current))
        return base

    def seeds(self, number, length):
        first, current_start = None, None
        for endpoint in range(length - 1, 5, -1):  # fixed seed length = 7
            self.check()
            start, match_length = self.interval(number, endpoint)
            if match_length >= 7 and (current_start is None or start < current_start):
                first = self.insert(first, self.node(number, endpoint, start, match_length))
                current_start = start
            if start <= 1:
                break
        return first

    def variants(self, first):
        while first is not None:
            self.check()
            yield first
            row = self.match(first)
            first = row[4] if row[4] is not None else row[5]

    def evaluations(self, first, minimum):
        stack = [(first, False)]
        while stack:
            self.check()
            if len(stack) > self.limits.max_traversal_depth:
                raise GreedyReplayError("Greedy evaluation traversal depth exceeded; no matches were dropped")
            node, visited = stack.pop()
            if visited:
                yield node
                continue
            row = self.match(node)
            stack.append((node, True))
            if row[5] is not None and self.match(row[5])[3] >= minimum:
                stack.append((row[5], False))
            if row[4] is not None:
                stack.append((row[4], False))

    def add(self, object_id, priority, sequence, num_mm=0, diff=0, last_mm=None, matchlen=0, checked=False, fragment=None):
        self.check()
        if self.candidates >= self.limits.max_candidates:
            raise GreedyReplayError("Greedy candidate limit exceeded; queue was not truncated")
        self.db.execute("INSERT INTO queue(object,priority,sequence,num_mm,diff,last_mm,matchlen,checked,fragment) VALUES (?,?,?,?,?,?,?,?,?)",
                        (object_id, priority, sequence, num_mm, diff, last_mm, matchlen, int(checked), fragment))
        self.candidates += 1
        self.quota()

    def pop(self, object_id, best):
        row = self.db.execute("SELECT id,priority,sequence,num_mm,diff,last_mm,matchlen,checked,fragment FROM queue "
                              "WHERE object=? ORDER BY priority DESC,id LIMIT 1", (object_id,)).fetchone()
        if row is None or row[1] < best:
            return None
        self.db.execute("DELETE FROM queue WHERE id=?", (row[0],))
        return row

    def listed_taxa(self, object_id, nodes):
        """v3 generator: the first <=21 distinct taxa of the chosen matches, as v1 reads them.

        v1 reads each chosen match's occurrences in global suffix order (suffix
        text, then global record ordinal) and stops once more than 20 taxa were
        seen. Here every part lists the match word in pages of its own suffix-array
        order; all parts get every page request. An occurrence is consumed only
        when no part can still list an earlier one (k-way merge bound), so the
        consumed sequence is exactly v1's prefix. Each part's listed interval must
        equal the interval it answered for the match (empty if it answered shorter).
        """
        db, taxids, reference = self.db, set(), self.reference
        for node in nodes:
            if len(taxids) > 20:
                break
            number, endpoint, start, length = self.match(node)[:4]
            word = db.execute("SELECT sequence FROM requests WHERE round=?", (number,)).fetchone()[0][start:start + length]
            answered = {part: (0, 0) for part in self.parts}
            for part, begin, stop in db.execute("SELECT part,begin,stop FROM endpoints WHERE round=? AND endpoint=? AND length=?",
                                                (number, endpoint, length)):
                answered[part] = (begin, stop)
            previous, pages, cursor, skip, count = {}, [], None, 0, self.listing_page
            while True:
                page, _ = yield self.request(object_id, "L", word, skip, count=count, previous=previous)
                pages.append(page)
                bound = None
                for part, begin, stop, seen, record, position, local in db.execute(
                        "SELECT part,begin,stop,seen,last_record,last_position,last_local FROM endpoints WHERE round=?",
                        (page,)).fetchall():
                    # (The page size itself was checked against the interval while ingesting.)
                    if (begin, stop) != answered[part]:
                        raise GreedyReplayError("Listed occurrences disagree with the part's interval answer")
                    if skip + seen < stop - begin:  # this part may still list earlier keys than others
                        candidate = (reference.text(part, local, position), record)
                        bound = min(bound, candidate) if bound is not None else candidate
                listed = []
                for part, record, position, local in db.execute(
                        "SELECT part,record,position,local FROM occurrences WHERE round IN (SELECT value FROM json_each(?))",
                        (json.dumps(pages),)):
                    self.check()
                    order = (reference.text(part, local, position), record)  # BINARY suffix, then global ordinal
                    if (cursor is None or order > cursor) and (bound is None or order <= bound):
                        listed.append((order, reference.record(part, local)[3]))
                listed.sort(key=lambda item: item[0])
                for order, taxid in listed:
                    self.check()
                    if len(taxids) > 20:
                        return taxids
                    taxids.add(taxid)
                    cursor = order
                if bound is None:
                    break
                skip, count = skip + count, min(count * 2, LISTING_MAX_PAGE)
        return taxids

    def object(self, object_id, query_length):
        """Generator: yields each request; receives (round, value) after all parts answered."""
        profile, db = self.prepared.profile, self.db
        yield self.request(object_id, "N", object_id)
        if query_length is None:
            return LocalResult(object_id, "U", 0, 0), dict(latent_score=0, query_length=None, bitscore=None, evalue=None, interval_count=0)
        diagonal = dict(db.execute("SELECT aa,value FROM prep.diagonal WHERE object=?", (object_id,)))
        substitutions = {aa: list(db.execute("SELECT replacement,value FROM prep.substitutions WHERE object=? AND aa=? ORDER BY ordering", (object_id, aa))) for aa in AMINO_ACIDS}

        def score(sequence, diff=0):
            return max(0, sum(diagonal[aa] for aa in sequence) + diff)

        db.execute("DELETE FROM queue WHERE object=?", (object_id,))
        db.execute("DELETE FROM chosen WHERE object=?", (object_id,))
        for fragment, priority, sequence in db.execute("SELECT fragment,score,sequence FROM prep.fragments WHERE object=? ORDER BY fragment", (object_id,)).fetchall():
            self.add(object_id, priority, sequence, fragment=fragment)
        best = 0
        while True:
            self.check()
            candidate = self.pop(object_id, best)
            if candidate is None:
                break
            while not candidate[7] and candidate[8] is not None:
                masks = db.execute("SELECT left_pos,right_pos FROM prep.masks WHERE object=? AND fragment=? ORDER BY ordering", (object_id, candidate[8]))
                start, masked = 0, False
                for left, right in masks:
                    masked = True
                    piece = candidate[2][start:left]
                    if len(piece) > profile.min_length and score(piece) >= profile.min_score:
                        self.add(object_id, score(piece), piece, checked=True)
                    start = right + 1
                if not masked:
                    break
                piece = candidate[2][start:]
                if len(piece) > profile.min_length and score(piece) >= profile.min_score:
                    self.add(object_id, score(piece), piece, checked=True)
                candidate = self.pop(object_id, best)
                if candidate is None:
                    break
            if candidate is None:
                break
            insertion, priority, sequence, num_mm, diff, last_mm, matchlen, checked, fragment = candidate
            self.event(object_id, "search", seq=sequence, num_mm=num_mm, diff=diff, best_before=best, priority=priority, insertion=insertion)
            if num_mm:
                number, _ = yield self.request(object_id, "T", sequence, matchlen)
                start, length = self.interval(number, len(sequence) - 1)
                minimum = profile.min_length if num_mm == profile.mismatches else matchlen
                first = self.node(number, len(sequence) - 1, start, length) if length >= minimum else None
            else:
                number, _ = yield self.request(object_id, "A", sequence)
                first = self.seeds(number, len(sequence))
            if first is None:
                continue
            if profile.mismatches > 0 and num_mm < profile.mismatches:
                for node in self.variants(first):
                    row = self.match(node)
                    if row[2] <= 0 or row[1] + 1 < profile.min_length:
                        continue
                    position = row[2] - 1
                    if last_mm is not None and position >= last_mm:
                        raise GreedyReplayError("Mismatch order differs from pinned native source")
                    prefix, original = sequence[:row[1] + 1], sequence[position]
                    unsigned = (score(prefix, diff) - diagonal[original]) & 0xffffffff
                    for replacement, substitution in substitutions[original]:
                        value = (unsigned + substitution) & 0xffffffff
                        value = value if value < 0x80000000 else value - 0x100000000
                        if value < best or value < profile.min_score:
                            break
                        modified = prefix[:position] + replacement + prefix[position + 1:]
                        child_number, _ = yield self.request(object_id, "B", modified[position:])
                        # The seed occurs somewhere: v1/v2 listed it, v3 reports a non-empty interval.
                        exists = ("SELECT 1 FROM endpoints WHERE round=? AND stop>begin LIMIT 1" if self.listing
                                  else "SELECT 1 FROM occurrences WHERE round=? LIMIT 1")
                        if db.execute(exists, (child_number,)).fetchone():
                            child_diff = diff + substitution - diagonal[replacement]
                            self.add(object_id, value, modified, num_mm + 1, child_diff, position, row[3] + 1, True)
                            self.event(object_id, "variant", seq=modified, num_mm=num_mm + 1, diff=child_diff, priority=value, position=position)
            if self.match(first)[3] < profile.min_length:
                continue
            for node in self.evaluations(first, profile.min_length):
                row = self.match(node)
                match_sequence = sequence[row[2]:row[2] + row[3]]
                value = score(match_sequence, diff)
                self.event(object_id, "evaluate", seq=match_sequence, score=value, num_mm=num_mm)
                if value < profile.min_score:
                    continue
                if value > best:
                    best = value
                    db.execute("DELETE FROM chosen WHERE object=?", (object_id,))
                if value == best and db.execute("SELECT count(*) FROM chosen WHERE object=?", (object_id,)).fetchone()[0] < 20:
                    db.execute("INSERT INTO chosen(object,match_id) VALUES (?,?)", (object_id, node))
            self.quota()
        count = db.execute("SELECT count(*) FROM chosen WHERE object=?", (object_id,)).fetchone()[0]
        info = dict(latent_score=best, query_length=float(query_length), bitscore=None, evalue=None, interval_count=count)
        if not count:
            return LocalResult(object_id, "U", 0, 0), info
        db_length = self.reference.total_residues
        _, evalue = yield self.request(object_id, "V", str(best), query_length=query_length, db_length=db_length,
                                       threshold=profile.max_evalue)
        info.update(bitscore=evalue[0], evalue=evalue[1])
        self.event(object_id, "evalue", score=best, bitscore=evalue[0], evalue=evalue[1], decision=evalue[2], interval_count=count)
        if evalue[2] == "reject":
            return LocalResult(object_id, "U", 0, 0), info
        nodes = [node for (node,) in db.execute("SELECT match_id FROM chosen WHERE object=? ORDER BY ordering", (object_id,))]
        taxids = (yield from self.listed_taxa(object_id, nodes)) if self.listing else set()
        for node in [] if self.listing else nodes:
            row = self.match(node)
            occurrences = sorted(
                ((self.reference.text(part, local, position), record), self.reference.record(part, local)[3])
                for part, record, position, local in db.execute(
                    "SELECT o.part,o.record,o.position,o.local FROM occurrences o JOIN endpoints e USING(round,part,endpoint) "
                    "WHERE o.round=? AND o.endpoint=? AND e.length=?", (row[0], row[1], row[3])))
            for _, taxid in occurrences:
                self.check()
                if len(taxids) > 20:
                    break
                taxids.add(taxid)
        if not taxids:
            return LocalResult(object_id, "U", 0, 0), info
        taxid = next(iter(taxids))
        for other in taxids:
            lineage = set(_lineage(self.taxonomy, taxid, self.reference.limits.max_taxonomy_depth))
            taxid = next(node for node in _lineage(self.taxonomy, other, self.reference.limits.max_taxonomy_depth) if node in lineage)
        self.event(object_id, "classify", taxids=sorted(taxids), taxid=taxid, score=best, interval_count=count)
        return LocalResult(object_id, "C", taxid, best), info


def run_greedy_parts(prepared: GreedyPrepared, reference: MemReference,
                     parts: Mapping[str, str | Path], adapter, destination: str | Path,
                     state_path: str | Path, *, latent_output: str | Path | None = None,
                     coverage_output: str | Path | None = None,
                     check_cancelled: Callable[[], None] | None = None,
                     progress: Callable[[str], None] | None = None) -> GreedyReplaySummary:
    """Replay a complete chunk; any failure leaves no published final output.

    Protocol files and disk state remain as diagnostic evidence. A caller may
    restart an unfinished chunk in a new owned directory; implicit mutation or
    recovery of an uncommitted queue is deliberately forbidden.
    """
    if set(parts) != set(reference.parts):
        raise GreedyReplayError("Exactly every selected part is required")
    check, progress = check_cancelled or _noop, progress or (lambda message: None)
    prepared.verify(reference, check)
    adapter.inspect_engine(required_greedy_frontier=True)
    state, target = Path(state_path).resolve(), Path(destination).resolve()
    latent_target = Path(latent_output).resolve() if latent_output is not None else None
    coverage_target = Path(coverage_output).resolve() if coverage_output is not None else None
    targets = [path for path in (target, latent_target, coverage_target) if path is not None]
    if any(path.exists() for path in targets):
        raise FileExistsError("Greedy final/latent output already exists")
    if len(set(targets)) != len(targets):
        raise GreedyReplayError("Greedy result and latent-score paths must differ")
    replay = _Replay(prepared, reference, {p: Path(v).resolve() for p, v in parts.items()}, adapter, state, check, progress)
    temporary = latent_temporary = coverage_temporary = None
    try:
        replay.open_sessions()
        resident = len(replay.sessions)
        # Lockstep only when some part cannot stay loaded: then each such part
        # is loaded once per batch of all chunk objects instead of per request.
        # With every part resident and in-memory answers, up to PIPELINE_OBJECTS
        # objects are pipelined through all parts at once (run_objects).
        width = (1 if replay.transport != "session" else prepared.objects if resident < len(parts)
                 else 1 if replay.keep_protocol else min(prepared.objects, PIPELINE_OBJECTS))
        classified = 0

        def done(ordinal, answer, info):
            nonlocal classified
            classified += answer.status == "C"
            replay.db.execute("INSERT INTO answers VALUES (?,?,?,?,?,?,?,?,?,?)",
                              (ordinal, answer.object_id, answer.status, answer.taxid, answer.metric, info["latent_score"],
                               info["query_length"], info["bitscore"], info["evalue"], info["interval_count"]))
            replay.db.commit()
            replay.quota()

        rows = replay.db.execute("SELECT ordinal,id,query_length FROM prep.objects ORDER BY ordinal").fetchall()
        replay.run_objects(rows, width, done)
        replay.close_sessions()
        if replay.part_requests != replay.rounds * len(parts):
            raise GreedyReplayError("Not every Greedy request visited every selected part")
        prepared.verify(reference, check)
        for table, path_column, hash_column in (("requests", "request_path", "request_sha256"),
                                                ("part_answers", "response_path", "response_sha256")):
            for path, expected in replay.db.execute(f"SELECT {path_column},{hash_column} FROM {table} WHERE {path_column}<>''"):
                check()
                if _hash(state.parent / path, check) != expected:
                    raise GreedyReplayError("A pinned native Greedy protocol file changed before publication")
        for part, index in replay.parts.items():
            if _hash(index, check) != replay.index_pins[part]:
                raise GreedyReplayError("Pinned Greedy index changed before publication")
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.parent / (target.name + "." + uuid.uuid4().hex + ".tmp")
        with temporary.open("x", encoding="ascii", newline="\n") as output:
            for object_id, status, taxid, metric in replay.db.execute("SELECT object,status,taxid,metric FROM answers ORDER BY ordinal"):
                check()
                output.write(LocalResult(object_id, status, taxid, metric).tsv())
            output.flush()
            os.fsync(output.fileno())
        if latent_target is not None:
            latent_target.parent.mkdir(parents=True, exist_ok=True)
            latent_temporary = latent_target.parent / (latent_target.name + "." + uuid.uuid4().hex + ".tmp")
            with latent_temporary.open("x", encoding="ascii", newline="\n") as output:
                columns = ("object_id", "status", "taxid", "metric", "latent_score", "query_length", "bitscore", "evalue", "interval_count")
                for row in replay.db.execute("SELECT object,status,taxid,metric,latent_score,query_length,bitscore,evalue,interval_count FROM answers ORDER BY ordinal"):
                    check()
                    output.write(json.dumps(dict(zip(columns, row)), sort_keys=True) + "\n")
                output.flush()
                os.fsync(output.fileno())
        if coverage_target is not None:
            coverage_target.parent.mkdir(parents=True, exist_ok=True)
            coverage_temporary = coverage_target.parent / (coverage_target.name + "." + uuid.uuid4().hex + ".tmp")
            with coverage_temporary.open("x", encoding="ascii", newline="\n") as output:
                for (object_id,) in replay.db.execute("SELECT object FROM answers ORDER BY ordinal"):
                    check()
                    queries = replay.db.execute("SELECT count(*) FROM requests WHERE object=?", (object_id,)).fetchone()[0]
                    part_requests = replay.db.execute("SELECT count(*) FROM requests r JOIN part_answers p USING(round) WHERE r.object=?", (object_id,)).fetchone()[0]
                    acknowledgements = replay.db.execute("SELECT count(*) FROM requests r JOIN acknowledgements a USING(round) WHERE r.object=?", (object_id,)).fetchone()[0]
                    if part_requests != queries * len(parts) or acknowledgements != len(parts):
                        raise GreedyReplayError("Object coverage lacks explicit all-part acknowledgement")
                    output.write(json.dumps(dict(object_id=object_id, parts=list(parts), queries=queries,
                                                 part_requests=part_requests, protocol=replay_protocol(adapter)),
                                            sort_keys=True) + "\n")
                output.flush()
                os.fsync(output.fileno())
        check()
        if latent_target is not None:
            os.replace(latent_temporary, latent_target)
        if coverage_target is not None:
            os.replace(coverage_temporary, coverage_target)
        os.replace(temporary, target)
        return GreedyReplaySummary(prepared.objects, classified, len(parts), replay.rounds, replay.part_requests,
                                   replay.candidates, protocol=replay_protocol(adapter), transport=replay.transport,
                                   resident_parts=resident, lockstep_objects=width, index_loads=replay.index_loads,
                                   listing_requests=replay.listing_requests,
                                   listed_occurrences=replay.listed_occurrences)
    finally:
        if replay.sessions:
            replay.close_sessions(GreedyReplayError("Greedy chunk stopped before its frontier sessions closed"))
        try:
            # Keep every answer received so far as diagnostic evidence of a
            # failed/cancelled chunk (it is never reused; the chunk restarts).
            replay.db.commit()
        except sqlite3.Error:
            pass
        replay.db.close()
        replay.taxonomy.close()
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        if latent_temporary is not None:
            latent_temporary.unlink(missing_ok=True)
        if coverage_temporary is not None:
            coverage_temporary.unlink(missing_ok=True)
