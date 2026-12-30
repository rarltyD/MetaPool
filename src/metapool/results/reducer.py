"""Check a monolithic job's Kaiju output and write its classification, with SSD-backed read state.

runtime/jobs.py calls reduce_outputs only for a monolithic job: one part, whose output must hold every expected ordinal exactly once, with valid
taxids. Its lines are then written in input order.

Given several parts, the function still applies the rule «larger score or
length wins, equal ones go to their LCA». That is the merge of final local
answers tested first in docs/equivalence_report.md, and it is known NOT to
equal the monolith in Kaiju 1.10.3 (early stops, longest seeds, the caps of
20 SIs / 21 taxids, the whole-index E-value). No job uses it for parts: MEM
and Greedy over parts replay Kaiju's decisions instead (runtime/mem_v2_jobs.py,
runtime/greedy_jobs.py). The multi-part branch is kept for its unit tests.
"""

from dataclasses import dataclass
from pathlib import Path
import os
import sqlite3
import tempfile
from typing import Callable, Iterable, Mapping, Sequence

from metapool.engines.kaiju.output import LocalResult, OutputError, parse_results
from .taxonomy import Taxonomy


class ReductionError(ValueError):
    pass


@dataclass(frozen=True)
class ReductionSummary:
    objects: int
    classified: int
    parts: int


@dataclass(frozen=True)
class Difference:
    object_id: str
    reference: tuple[str, int, int] | None
    candidate: tuple[str, int, int] | None


def reduce_outputs(part_outputs: Mapping[str, str | Path], nodes: str | Path,
                   expected_ids: Iterable[str], expected_parts: Sequence[str],
                   destination: str | Path, state_path: str | Path,
                   result_filter: Callable[[LocalResult], LocalResult] | None = None,
                   taxonomy: Taxonomy | None = None) -> ReductionSummary:
    """Visit every supplied local result, reject incomplete output, then publish.

    Input IDs must be unique ordinal-based IDs assigned before the engine runs.
    Kaiju's output order is arbitrary (its threads reorder it); the destination
    is written in ordinal order. RAM for the object state is bounded by SQLite's
    8 MiB page cache; the taxonomy is in RAM. state_path must be a new path: this
    step always starts afresh (the part's checked output is the checkpoint).
    """
    if not expected_parts or len(set(expected_parts)) != len(expected_parts):
        raise ReductionError("Expected part IDs must be nonempty and unique")
    if set(part_outputs) != set(expected_parts):
        raise ReductionError("Every expected part is required exactly once")
    state_path = Path(state_path)
    if state_path.exists():
        raise ReductionError("State already exists; implicit resume is forbidden")
    if taxonomy is None:  # or an indexed copy of exactly this nodes.dmp (Taxonomy.from_index)
        taxonomy = Taxonomy.from_nodes(nodes)
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(state_path)
    temp_path = None
    try:
        db.execute("PRAGMA cache_size=-8192")
        db.execute("PRAGMA temp_store=FILE")
        db.execute("CREATE TABLE results (id TEXT PRIMARY KEY, ordinal INTEGER UNIQUE NOT NULL, "
                   "status TEXT NOT NULL DEFAULT 'U', taxid INTEGER NOT NULL DEFAULT 0, "
                   "metric INTEGER NOT NULL DEFAULT 0)")
        count = 0
        for count, object_id in enumerate(expected_ids, 1):
            if not object_id or any(c in object_id for c in "\t\r\n /"):
                raise ReductionError("Expected IDs must be canonical unique engine names")
            try:
                db.execute("INSERT INTO results (id, ordinal) VALUES (?, ?)", (object_id, count))
            except sqlite3.IntegrityError as error:
                raise ReductionError(f"Duplicate expected object ID {object_id}") from error
        db.commit()
        db.execute("CREATE TABLE seen (id TEXT PRIMARY KEY)")
        for part in expected_parts:
            part_count = 0
            try:
                for result in parse_results(part_outputs[part]):
                    part_count += 1
                    old = db.execute("SELECT status, taxid, metric FROM results WHERE id=?",
                                     (result.object_id,)).fetchone()
                    if old is None:
                        raise ReductionError(f"{part}: unknown object {result.object_id}")
                    try:
                        db.execute("INSERT INTO seen VALUES (?)", (result.object_id,))
                    except sqlite3.IntegrityError as error:
                        raise ReductionError(f"{part}: duplicate object {result.object_id}") from error
                    if result.status == "C":
                        # Validate every classified taxid, including lower-scoring hits.
                        taxonomy.lineage(result.taxid)
                    if result_filter is not None:
                        filtered = result_filter(result)
                        if filtered.object_id != result.object_id:
                            raise ReductionError("Result filter changed object identity")
                        result = filtered
                    if result.status == "C":
                        if old[0] == "U" or result.metric > old[2]:
                            new = result.fields()
                        elif result.metric == old[2]:
                            new = ("C", taxonomy.lca(old[1], result.taxid), result.metric)
                        else:
                            continue
                        db.execute("UPDATE results SET status=?, taxid=?, metric=? WHERE id=?",
                                   (*new, result.object_id))
                if part_count != count:
                    raise ReductionError(f"{part}: expected {count} objects, found {part_count}")
                db.execute("DELETE FROM seen")
                db.commit()
            except (OutputError, OSError, ValueError) as error:
                db.rollback()
                if isinstance(error, ReductionError):
                    raise
                raise ReductionError(f"{part}: {error}") from error
        classified = db.execute("SELECT count(*) FROM results WHERE status='C'").fetchone()[0]
        fd, temporary = tempfile.mkstemp(prefix=destination.name + ".", suffix=".tmp",
                                         dir=destination.parent)
        temp_path = Path(temporary)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            for row in db.execute("SELECT id, status, taxid, metric FROM results ORDER BY ordinal"):
                stream.write(LocalResult(*row).tsv())
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, destination)
        return ReductionSummary(count, classified, len(expected_parts))
    finally:
        db.close()
        if temp_path is not None and temp_path.exists():
            temp_path.unlink()
        # Keep state for diagnostics on error; it is never a complete result.


def compare_outputs(reference: str | Path, candidate: str | Path) -> list[Difference]:
    """Per-object differences of two small outputs (tests); results/compare_kaiju.py compares real results."""
    def load(path):
        values = {}
        for result in parse_results(path):
            if result.object_id in values:
                raise ReductionError(f"Duplicate comparison ID {result.object_id}")
            values[result.object_id] = result.fields()
        return values
    left, right = load(reference), load(candidate)
    return [Difference(key, left.get(key), right.get(key))
            for key in sorted(set(left) | set(right)) if left.get(key) != right.get(key)]
