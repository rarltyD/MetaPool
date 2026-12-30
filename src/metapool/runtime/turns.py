"""Analyses in turns: many samples, as many at a time as the disk holds.

With a box ticked in the window, an analysis of 10-20 samples runs in turns. MetaPool reads
every sample once and counts what an analysis of it writes before its search (the import copy,
the canonical FASTA, reads.jsonl), splits the samples into turns that each fit the disk by the
job's own rules — largest samples first, so they run while the disk is emptiest — and runs the
turns one after another as ordinary batch analyses. A read is classified on its own and searched
in every part whatever else is in its batch (input.canonicalize_samples), so a sample's results
do not depend on its turn; the tables of a whole batch cover the samples of one turn.

`count_sample` and `jsonl_bytes` mirror runtime/input.py exactly (a unit test compares them
with canonicalize_samples). `need` and `fits` apply the job's own rules, imported: the start
reserve of jobs.py, checked before and after the import, and for Greedy by levels what
greedy_jobs._LevelGroups.begin asks before every group, with the copies of the results that stay
on the drive kept out. `plan_turns` makes the turns from the rooms measured now: a
plan for the user to see — each turn is planned again with the rooms measured when it starts.
"""
from __future__ import annotations

import hashlib
import json
import os
from itertools import zip_longest
from pathlib import Path

from metapool.runtime.input import ascii_letters, names_differ, normalized_name, read_records

OBJECT_ID = len("mp000000000001")  # canonical object IDs (input.py)


def _text_bytes(text: str) -> int:
    """A header's length inside json.dumps(..., ensure_ascii=False), quotes left out."""
    if text.isascii() and text.isprintable() and '"' not in text and "\\" not in text:
        return len(text)
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8")) - 2


def _bytes(sequence: str) -> int:
    return len(sequence) if sequence.isascii() else len(sequence.encode("utf-8"))


def identity(path: str | Path) -> list[int]:
    """A file as it is now, for the count cache and the snapshot check: size, times of change."""
    status = os.stat(path)
    # Linux's ctime cannot be set back by a copy that keeps the times (on Windows it is the time
    # of creation, and deprecated: the count runs in Linux, Windows only in the unit tests)
    return [status.st_size, status.st_mtime_ns] + ([status.st_ctime_ns] if os.name != "nt" else [])


def file_sha256(path: str | Path, *, check=None) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for number, block in enumerate(iter(lambda: stream.read(1024 * 1024), b""), 1):
            if check is not None and number % 64 == 0:
                check()
            digest.update(block)
    return digest.hexdigest()


def count_sample(first: str | Path, second: str | Path | None = None, *, check=None) -> dict:
    """One sample read once, as input.canonicalize_samples will read it: its objects (reads or
    pairs), the bytes of its import copies, of its canonical FASTA (both mates) and the parts of
    its reads.jsonl rows that do not depend on the batch. Raises ValueError as the job would: also
    for an empty sample and for mates whose names differ. `sha256`: the files' bytes
    as they were counted — a turn's job must pin these very bytes (wsl_client.create); a file that
    changes while it is counted is refused. `identity`: the files' size and times when counted."""
    paths = [first] + ([second] if second is not None else [])
    before = [identity(path) for path in paths]
    objects = canonical = headers = 0
    lengths: dict[tuple[int, int | None], int] = {}
    ones = read_records(first)
    pairs = (zip_longest(ones, read_records(second)) if second is not None else ((one, None) for one in ones))
    for one, two in pairs:
        if one is None or (second is not None and two is None):
            raise ValueError("R1/R2 object counts differ")
        objects += 1
        if check is not None and objects % 65536 == 0:
            check()
        if two is not None and normalized_name(one.header) != normalized_name(two.header):
            raise ValueError(names_differ(one.header, two.header, objects))
        canonical += 2 + OBJECT_ID + 1 + _bytes(one.sequence)          # ">mp…\n" + sequence + "\n"
        headers += _text_bytes(one.header)
        key: tuple[int, int | None] = (ascii_letters(one.sequence), None)
        if two is not None:
            canonical += 2 + OBJECT_ID + 1 + _bytes(two.sequence)
            headers += _text_bytes(two.header)
            key = (key[0], ascii_letters(two.sequence))
        lengths[key] = lengths.get(key, 0) + 1
    if objects < 1:
        raise ValueError("The input contains no reads or read pairs")     # jobs.py refuses it so
    # input.py: query_length = len1 / 3.0, then += len2 / 3.0, written by json.dumps (repr)
    query = sum(n * len(repr(a / 3.0 + b / 3.0 if b is not None else a / 3.0)) for (a, b), n in lengths.items())
    digests = [file_sha256(path, check=check) for path in paths]
    if [identity(path) for path in paths] != before:
        raise ValueError("The file changed while it was counted")
    size = sum(item[0] for item in before)
    return {"objects": objects, "paired": second is not None, "input_bytes": size, "canonical_bytes": canonical,
            "header_json_bytes": headers, "query_length_repr_bytes": query, "sha256": digests, "identity": before}


def counting(context=None):
    """The work of runtime/helpers.py for the counts: one sample, a refusal with the name of its file."""
    def work(first, second, check) -> dict:
        try:
            return count_sample(first, second, check=check)
        except ValueError as error:
            raise ValueError(f"{Path(first).name}: {error}") from error
    return work


def _digits(first: int, last: int) -> int:
    """Sum of len(str(k)) for k in first..last."""
    total, low = 0, 1
    for width in range(1, 20):
        a, b = max(first, low), min(last, low * 10 - 1)
        if a <= b:
            total += (b - a + 1) * width
        low *= 10
    return total


def jsonl_bytes(rows: list[dict]) -> int:
    """reads.jsonl of these samples as one analysis, in this order (input.py's rows, exactly)."""
    batch = len(rows) > 1
    total = ordinal = 0
    for index, row in enumerate(rows, 1):
        empty = {"id": "m" * OBJECT_ID, "ordinal": 0, "header1": "", "header2": "" if row["paired"] else None,
                 "query_length": 0.0}
        if batch:
            empty["sample"] = index
        # the empty row less its "0" ordinal and its "0.0" query length, plus the newline
        fixed = len(json.dumps(empty, ensure_ascii=False)) - 1 - 3 + 1
        n = row["objects"]
        total += (n * fixed + row["header_json_bytes"] + row["query_length_repr_bytes"]
                  + _digits(ordinal + 1, ordinal + n))
        ordinal += n
    return total


def need(rows: list[dict], *, levels: bool, copies: int) -> dict:
    """What one analysis of these samples needs, by the job's own rules — one
    implementation, imported: jobs.start_reserve and greedy_jobs.levels_need.

    `planned`: bytes of the room as the job plans it (platform/disk.planning_room, which counts
    the blocks the Linux disk holds): what is written before the search (the import copies, the
    canonical FASTA, reads.jsonl), the copies of the results kept on that drive, the floor, and
    the search — for Greedy by levels what the job needs to finish (levels_need), else the room
    for its results (MEM and Greedy with every part in memory size no files of their own; the
    disk guard watches the rest).
    `strict`: bytes of the room as the drive shows it (room()): the start reserve, checked before
    the inputs are copied and again when the job is created, after they are; and the copies,
    checked before every group — counted as if every byte written before went to new blocks.
    `copies`: copies of the results that stay on the drive of the Linux disk — the window's own
    (when its folder is on that drive) and the one saved to the chosen folder (when that is)."""
    from metapool.platform.disk import FLOOR
    from metapool.runtime import greedy_jobs
    from metapool.runtime.jobs import start_reserve
    objects = sum(row["objects"] for row in rows)
    inputs = sum(row["input_bytes"] for row in rows)
    canonical = sum(row["canonical_bytes"] for row in rows)
    written = inputs + canonical + jsonl_bytes(rows)
    kept = copies * objects * greedy_jobs.RESULTS_PER_OBJECT
    if levels:
        cost = max(canonical / max(objects, 1) * greedy_jobs.LEVELS_PRIOR_RATIO, 1.0)   # _LevelGroups.cost
        search = greedy_jobs.levels_need(objects, objects, cost)
    else:
        search = objects * greedy_jobs.RESULTS_PER_OBJECT
    return {"objects": objects, "planned": written + kept + FLOOR + search,
            "strict": max(inputs + start_reserve(inputs), written + kept) + FLOOR}


def fits(rows: list[dict], rooms: dict, *, levels: bool, copies: int) -> bool:
    """Whether one analysis of these samples starts and finishes in these rooms
    ({"planned": ..., "strict": ...}, bytes)."""
    wanted = need(rows, levels=levels, copies=copies)
    return rooms["planned"] >= wanted["planned"] and rooms["strict"] >= wanted["strict"]


def plan_turns(rows: list[dict], rooms: dict, *, levels: bool, copies: int, stays: int | None = None,
               most: int = 64) -> dict:
    """Turns of these samples (indices into `rows`), largest first; each turn takes as many as fit
    beside it (at most `most`, a batch's limit), larger before smaller, and keeps the user's order
    inside. A turn needs room for its `copies` while it runs; the `stays` copies a finished turn
    leaves on the drive (default: all of them) are taken off both rooms of the turns after it, at
    the reserve per read (results are usually about half of it) — the window's own copy does
    not stay when each turn is kept only in the chosen folder. Its Linux copy is deleted before the
    next turn (wsl_worker.release_run). A plan for the user to see: each turn is planned again with
    the rooms measured when it starts. `unfit`: samples that do not fit even alone after the turns
    before them."""
    from metapool.runtime.greedy_jobs import RESULTS_PER_OBJECT
    stays = copies if stays is None else stays
    order = sorted(range(len(rows)), key=lambda index: (-rows[index]["objects"], index))
    turns, left, room = [], list(order), dict(rooms)
    while left:
        turn: list[int] = []
        for index in list(left):
            if len(turn) >= most:
                break
            if fits([rows[i] for i in sorted(turn + [index])], room, levels=levels, copies=copies):
                turn.append(index)
                left.remove(index)
        if not turn:
            break
        turn.sort()
        turns.append(turn)
        kept = stays * sum(rows[i]["objects"] for i in turn) * RESULTS_PER_OBJECT
        room = {key: value - kept for key, value in room.items()}
    return {"turns": turns, "unfit": sorted(left)}
