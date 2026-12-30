"""A group of Greedy by levels that turns out larger than the disk is cut to its first chunks, where it stands.

A group (greedy_jobs) loads every database part once per pass, so a job should have as few groups as the
disk allows. Sized by twice a guess, to be safe from the disk guard, which stops the job, the first group on
nr_euk 2026 was 525,568 of 11,730,185 pairs, although all of them would have fitted in one. So the first
group is sized by what a read is expected to take, and before every pass, once its requests are written and
their size is known, `to_come` forecasts what the rest of the group will write. When the disk would not hold
that, `cut_passes` shortens the finished passes to the group's first chunks and the job goes on with those; the
chunks left out open the next group.

Why this changes no answer: nothing in the passes crosses chunks, a pass's requests and its fold have one row per
request in the order of the chunks, and a row's answer depends on that row alone. So the first rows of a pass are
the pass of the first chunks. That is not taken on trust: after a cut the passes are entered again as a resumed
job enters them (greedy_jobs._run_levels), every request file is planned anew from the chunks themselves, and a
pass is kept only when its requests have the SHA-256 the cut gave them.

A stop at any moment of a cut costs time only. The plan of the smaller group is written first, so a resume
prepares those chunks; the folder's identity.json, which names the chunks, is written last, so until then the
folder belongs to another group and is searched afresh.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from .store import JobError, atomic_json, fsync_paths

# How the files of a group grow from pass to pass. Measured in bytes per object on the medium fixture's database
# (3 parts), 1,536-2,000 pairs each: the fixture's own proteins read back, real 2x250 MiSeq pairs, and two bee
# metagenomes (tests/unit/test_levels_room.py holds the table). A fold is a line of digits a request: 0.43-0.46
# of a B pass's requests, 0.04-0.06 of a T pass's. The first T pass is 1.3-2.1 times the first B pass, the second
# B pass 1.1-1.3 times the first, and every later pass 0.9-1.0 times the one before it of its kind. The figures
# below are the middle of those, not the largest: a forecast too low is mended before the next pass, and a cut
# made late loses no pass, while a cut made needlessly costs a group, every part loaded again for every pass.
B_FOLD, T_FOLD = 0.46, 0.06
FIRST_T, SECOND_B = 1.6, 1.2
# The rows of the words the replay names (P1, P2): 5-410 bytes an object there, but 19.65 occurrences a pair of ~55
# bytes each on nr_euk 2026 (measured on published chunks), and the words
LISTING_PER_OBJECT = 1280
CUT_TO = 0.95  # a cut leaves this share of the room it aims at


class LevelsCut(Exception):
    """The group goes on with its first `chunks` chunks: its finished passes have been shortened to them."""

    def __init__(self, chunks: int):
        super().__init__(f"the group is cut to its first {chunks} chunks")
        self.chunks = chunks


def to_come(names: list[str], at: str, requests: dict[str, int], parallel: int, after: float = 0.0) -> float:
    """Bytes the group will still write from pass `at` on, at its fullest. `names`: the group's passes in order;
    `requests`: the bytes of the request files written so far, `at`'s among them; `parallel`: parts at once
    (a pass holds that many parts' folds beside its own, and one more while two are joined); `after`: what comes
    after the last pass (the listings, the published chunks). The parts' folds of a pass are gone when the next one
    begins, so its fullest moment is one pass's or the end, not all of them together."""
    if at == "A":
        raise ValueError("the first pass says nothing yet about the others")
    total, fullest, sizes = 0.0, 0.0, dict(requests)
    for name in names[names.index(at):]:
        level, kind = int(name[:-1]), name[-1]
        if name not in sizes:
            before = sizes.get(f"{level - 1}{kind}")
            if before is None:  # the first T pass (a B pass always has an earlier one here)
                sizes[name] = FIRST_T * sizes[f"{level}B"]
            else:
                sizes[name] = before * (SECOND_B if name == "2B" else 1.0)
            total += sizes[name]
        fold = sizes[name] * (B_FOLD if kind == "B" else T_FOLD)
        total += fold
        fullest = max(fullest, total + (parallel + 1) * fold)
    return max(fullest, total + after)


def chunks_that_fit(weights: list[int], objects: list[int], room: float, held: float, coming: float,
                    least: int) -> int:
    """How many of the group's first chunks the disk can hold to the end: all of them when `coming` bytes fit in
    `room`. Else the chunks whose share (of `weights`, their inputs) of what the passes hold now and will write
    fits in the room and the space the cut frees, but never fewer than the first ones that reach `least` objects."""
    if coming <= room:
        return len(weights)
    share = CUT_TO * max(0.0, room + held) / (coming + held)
    limit, weight, reads = share * sum(weights), 0, 0
    for number, (size, count) in enumerate(zip(weights, objects)):
        if reads >= least and weight + size > limit:
            return max(1, number)
        weight, reads = weight + size, reads + count
    return len(weights)


def _rows_before(path: Path, chunk: bytes, check) -> tuple[int, int, str]:
    """(bytes, rows, SHA-256) of the rows of a request file before the first one of `chunk` or a later chunk."""
    size, rows, digest, rest = 0, 0, hashlib.sha256(), b""
    with open(path, "rb") as handle:
        while block := handle.read(1 << 20):
            check()
            block = rest + block
            end = block.rfind(b"\n") + 1
            block, rest = block[:end], block[end:]
            if not block:
                continue
            last = block[block.rfind(b"\n", 0, end - 1) + 1:]
            if last.partition(b"\t")[0] >= chunk:  # the boundary is in this block
                kept = 0
                for row in block.splitlines(keepends=True):
                    if row.partition(b"\t")[0] >= chunk:
                        break
                    kept, rows = kept + len(row), rows + 1
                digest.update(block[:kept])
                return size + kept, rows, digest.hexdigest()
            digest.update(block)
            size, rows = size + end, rows + block.count(b"\n")
    if rest:
        raise JobError(f"Greedy levels: {path.name} ends inside a row")
    return size, rows, digest.hexdigest()


def _first_rows(path: Path, rows: int, check) -> tuple[int, str]:
    """(bytes, SHA-256) of the first `rows` lines of a fold."""
    size, digest, left = 0, hashlib.sha256(), rows
    with open(path, "rb") as handle:
        while left:
            block = handle.read(1 << 20)
            check()
            if not block:
                raise JobError(f"Greedy levels: {path.name} has fewer rows than its requests")
            lines = block.count(b"\n")
            if lines >= left:
                at = 0
                for _ in range(left):
                    at = block.index(b"\n", at) + 1
                block, lines = block[:at], left
            digest.update(block)
            size, left = size + len(block), left - lines
    return size, digest.hexdigest()


def cut_passes(folder: Path, names: list[str], kept: int, check) -> None:
    """Shortens every finished pass of `names` in a group's folder to the group's first `kept` chunks (`names`:
    those the caller has run or checked against their seals, for they are sealed anew here); everything
    else in the folder (the requests of the pass that was about to run, thresholds, listings) goes: it is written
    again. Needs no room but for the small JSON files. The plan of the smaller group must already be on disk."""
    folder = Path(folder)
    identity = json.loads((folder / "identity.json").read_text(encoding="utf-8"))
    chunks = identity["chunks"]
    if not 0 < kept < len(chunks):
        raise JobError("Greedy levels: a group can only be cut to some of its chunks")
    limit = chunks[kept][0].encode("ascii")
    finished = [name for name in names if (folder / f"{name}.done.json").is_file()]
    stay = {"identity.json"} | {f"{name}.{kind}" for name in finished for kind in ("requests", "fold", "done.json")}
    for path in folder.iterdir():
        if path.name not in stay:
            path.unlink()
    for name in finished:
        requests, fold = folder / f"{name}.requests", folder / f"{name}.fold"
        size, rows, requests_sha = _rows_before(requests, limit, check)
        fold_size, fold_sha = _first_rows(fold, rows, check)
        os.truncate(requests, size)
        os.truncate(fold, fold_size)
        fsync_paths([requests, fold])
        atomic_json(folder / f"{name}.done.json", {"requests": requests_sha, "outputs": {fold.name: fold_sha}})
    atomic_json(folder / "identity.json", {**identity, "chunks": chunks[:kept]})
