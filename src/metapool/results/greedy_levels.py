"""Greedy by levels: every part loaded once per pass, not all parts at once.

The coordinator (mpgreedy) replays Kaiju 1.10.3's Greedy loop; its requests to the
parts (frontier v3: A, B, T, L) are pure functions of a query string. With the
cutoff floored at b0 (the best exact-match score, b0 <= b*; Kaiju processes
exactly the candidates with key >= b*) the requests of the whole search are
known level by level (number of substitutions), so each level is ONE pass in
which every part, loaded alone (or a few in parallel), answers all of them:

  A (fragments and SEG pieces) -> b0;  for k = 1..mismatches: B, then T of the
  substitution variants;  then the replay with --defer-listing names the final
  words;  L pages (two passes);  final replay per chunk.

Parts answer through ``mpgreedy feed | kaiju-frontier --session | mpgreedy fold``
(the pinned worker); folds of the parts are combined (max / or). With mpgreedy v7 or
newer a B stage keeps the substitutions of one candidate in one row (``compact_rows``),
which every reader expands to exactly the rows it stands for. The replay runs
mpgreedy in oracle mode (no part sessions): a request outside the level tables
stops the job — the tables are never guessed. Design and checks:
docs/greedy_levels_design.md.
"""
from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Callable

LEVELS_PROTOCOL = "metapool-greedy-levels-v1"
# mpgreedy builds with feed/fold/combine and the oracle replay
# v3: also 13-bit residues; v4: shared residue header, block comparison;
# v5: the B checks of one candidate sent together; v6: score sets in the chunk input;
# v7: compact B rows; v8: a faster fold (the same requests, answers and folds);
# v9: v8 and `prepare` (the chunk input from Kaiju's preparation); v10: v9 with faster level tables;
# v11: the packed proteins read page by page when they do not fit in memory;
# v12: v11, with a disk read error, a cut row or a damaged offset an error
LEVELS_BUILDS = frozenset({"mpgreedy-v2-linux-ubuntu24-v1", "mpgreedy-dev3-linux-ubuntu24-v1",
                           "mpgreedy-v3-linux-ubuntu24-v1", "mpgreedy-v4-linux-ubuntu24-v1",
                           "mpgreedy-v5-linux-ubuntu24-v1", "mpgreedy-v6-linux-ubuntu24-v1",
                           "mpgreedy-v7-linux-ubuntu24-v1", "mpgreedy-v8-linux-ubuntu24-v1",
                           "mpgreedy-v9-linux-ubuntu24-v1", "mpgreedy-v10-linux-ubuntu24-v1",
                           "mpgreedy-v11-linux-ubuntu24-v1", "mpgreedy-v12-linux-ubuntu24-v1",
                           "mpgreedy-v12-linux-ubuntu24-v2"})  # the same program, other comments in its source
# builds whose chunk reader takes the score tables once per chunk (TD/TS/T rows)
SHARED_TABLE_BUILDS = frozenset({"mpgreedy-v6-linux-ubuntu24-v1", "mpgreedy-v7-linux-ubuntu24-v1",
                                 "mpgreedy-v8-linux-ubuntu24-v1", "mpgreedy-v9-linux-ubuntu24-v1",
                                 "mpgreedy-v10-linux-ubuntu24-v1", "mpgreedy-v11-linux-ubuntu24-v1",
                                 "mpgreedy-v12-linux-ubuntu24-v1", "mpgreedy-v12-linux-ubuntu24-v2"})


def levels_supported(package) -> bool:
    """The pinned mpgreedy package can run Greedy by levels."""
    return package is not None and Path(package.root).name in LEVELS_BUILDS


def tables_shared(package) -> bool:
    """The pinned mpgreedy package reads score sets, so chunk inputs carry each table once."""
    return package is not None and Path(package.root).name in SHARED_TABLE_BUILDS
AMINO = "ACDEFGHIKLMNPQRSTVWY"


class GreedyLevelsError(RuntimeError):
    pass


# ---------------- chunk input (mpgreedy read_chunk) ----------------
def read_chunk(path) -> list[dict]:
    objects, sets = [], {}
    with open(path, encoding="ascii") as stream:
        for line in stream:
            f = line.rstrip("\n").split("\t")
            # score sets, written once per chunk and named by objects (mpgreedy v6)
            if f[0] == "TD":
                entry = sets.setdefault(int(f[1]), {"subs": {}})
                if len(f) != 22 or "diag" in entry:
                    raise GreedyLevelsError("Malformed or repeated score-set diagonal")
                entry["diag"] = {aa: int(f[i + 2]) for i, aa in enumerate(AMINO)}
            elif f[0] == "TS":
                subs = sets.setdefault(int(f[1]), {"subs": {}})["subs"]
                if len(f) != 22 or len(f[2]) != 1 or f[2] in subs:
                    raise GreedyLevelsError("Malformed or repeated score-set substitution")
                subs[f[2]] = [(p.split(":")[0], int(p.split(":")[1])) for p in f[3:]]
            elif f[0] == "O":
                objects.append({"id": f[2], "query_length": f[3], "diag": {}, "subs": {}, "fragments": []})
            elif f[0] == "T":
                chosen = sets.get(int(f[2])) if len(f) == 3 else None
                if (chosen is None or f[1] != objects[-1]["id"] or objects[-1]["diag"] or objects[-1]["subs"]
                        or "diag" not in chosen or len(chosen["subs"]) != 20):
                    raise GreedyLevelsError("Malformed score-set reference")
                objects[-1]["diag"] = dict(chosen["diag"])
                objects[-1]["subs"] = {aa: list(pairs) for aa, pairs in chosen["subs"].items()}
            elif f[0] == "D":
                objects[-1]["diag"] = {aa: int(f[i + 2]) for i, aa in enumerate(AMINO)}
            elif f[0] == "S":
                objects[-1]["subs"][f[1]] = [(p.split(":")[0], int(p.split(":")[1])) for p in f[3:]]
            elif f[0] == "F":
                objects[-1]["fragments"].append({"score": int(f[2]), "seq": f[3], "masks": []})
            elif f[0] == "M":
                objects[-1]["fragments"][-1]["masks"].append((int(f[2]), int(f[3])))
            else:
                raise GreedyLevelsError("Unsupported chunk input row")
    return objects


def _score(o, seq, diff=0):
    return max(0, sum(o["diag"][c] for c in seq) + diff)


def _u32(value):
    return value & 0xFFFFFFFF


def _i32(value):
    value &= 0xFFFFFFFF
    return value - (1 << 32) if value >= 1 << 31 else value


# ---------------- planning (mirrors mpgreedy Coordinator::search) ----------------
def _seeds(lengths: list[int]) -> list[tuple[int, int, int]]:
    """mpgreedy seeds(): (endpoint, start, length) in discovery order."""
    nodes, current = [], None
    for endpoint in range(len(lengths) - 1, 5, -1):
        longest = lengths[endpoint]
        start = endpoint - longest + 1
        if longest >= 7 and (current is None or start < current):
            nodes.append((endpoint, start, longest))
            current = start
        if start <= 1:
            break
    return nodes


def _chain(nodes):
    """Nodes visited for substitutions: groups by length (longest first, mpgreedy
    insert() order inside a group); a group with samelen members ends the walk."""
    groups = {}
    for node in nodes:
        groups.setdefault(node[2], []).append(node)
    visited = []
    for length in sorted(groups, reverse=True):
        group = groups[length]
        visited.append(group[0])
        visited += list(reversed(group[1:]))
        if len(group) > 1:
            break
    return visited


def _level0(o, profile):
    out = []
    for fragment in o["fragments"]:
        if not fragment["masks"]:
            out.append((fragment["seq"], fragment["score"]))
            continue
        start, seq = 0, fragment["seq"]
        for left, right in fragment["masks"] + [(len(seq), None)]:
            piece = seq[start:left]
            if len(piece) > profile["min_length"] and _score(o, piece) >= profile["min_score"]:
                out.append((piece, _score(o, piece)))
            if right is not None:
                start = right + 1
    return out


def _children(o, candidate, nodes, floor, profile):
    seq, num_mm, diff = candidate["seq"], candidate["num_mm"], candidate["diff"]
    out = []
    for endpoint, start, length in (_chain(nodes) if num_mm == 0 else nodes):
        if start <= 0 or endpoint + 1 < profile["min_length"]:
            continue
        position = start - 1
        prefix = seq[:endpoint + 1]
        original = seq[position]
        unsigned = _u32(_score(o, prefix, diff) - o["diag"][original])
        for replacement, substitution in o["subs"][original]:
            value = _i32(unsigned + _u32(substitution))
            if value < floor or value < profile["min_score"]:
                break
            modified = prefix[:position] + replacement + prefix[position + 1:]
            out.append({"seq": modified, "priority": value, "num_mm": num_mm + 1,
                        "diff": diff + substitution - o["diag"][replacement],
                        "b_key": "B\t" + modified[position:], "t_key": f"T\t{modified}\t{length + 1}",
                        "matchlen": length + 1})
    return out


def stages(mismatches: int) -> list[str]:
    return ["A"] + [f"{k}{s}" for k in range(1, mismatches + 1) for s in "BT"]


def plan_chunk(objects, profile, values: dict, stage: str):
    """Request keys of ``stage`` for one chunk, from the folds of the earlier stages
    (``values``: key -> A lengths / B bool / T int); also the floors (b0) once A is known."""
    zero = {o["id"]: _level0(o, profile) for o in objects if o["query_length"]}
    if stage == "A":
        return [f"A\t{seq}" for cands in zero.values() for seq, _ in cands], {}
    floors, level = {}, {}
    for o in objects:
        if not o["query_length"]:
            continue
        best, nodes_of = 0, []
        for seq, priority in zero[o["id"]]:
            nodes = _seeds(values[f"A\t{seq}"])
            for endpoint, start, length in nodes:
                if length >= profile["min_length"]:
                    value = _score(o, seq[start:start + length])
                    if value >= profile["min_score"]:
                        best = max(best, value)
            nodes_of.append(({"seq": seq, "priority": priority, "num_mm": 0, "diff": 0}, nodes))
        floors[o["id"]] = best
        level[o["id"]] = nodes_of
    if stage == "F":  # floors only
        return [], floors
    by_id = {o["id"]: o for o in objects}
    target, kind = int(stage[:-1]), stage[-1]
    for depth in range(1, target + 1):
        pending = []
        for ident, nodes_of in level.items():
            for candidate, nodes in nodes_of:
                if candidate["priority"] >= floors[ident]:
                    pending += [(ident, c) for c in _children(by_id[ident], candidate, nodes, floors[ident], profile)]
        if depth == target and kind == "B":
            return [c["b_key"] for _, c in pending], floors
        pending = [(i, c) for i, c in pending if values[c["b_key"]]]
        if depth == target:
            return [c["t_key"] for _, c in pending], floors
        level = {}
        for ident, child in pending:
            longest = values[child["t_key"]]
            minimum = profile["min_length"] if child["num_mm"] == profile["mismatches"] else child["matchlen"]
            last = len(child["seq"]) - 1
            level.setdefault(ident, []).append((child, [(last, last - longest + 1, longest)] if longest >= minimum else []))
    raise GreedyLevelsError("Unknown Greedy level stage " + stage)


def compact_rows(keys) -> list[str]:
    """The request rows of one chunk's keys, each key once (mpgreedy plan byte for byte).

    The substitution variants of one candidate differ only in their first letter, and on a
    real database they were most of a levels job's disk (~56 of ~75 KB per read pair). Kept
    until the final replay, consecutive B keys with the same rest of the word are now one row
    ``b<TAB>LETTERS<TAB>SUFFIX``; its fold has one 0/1 per letter (``expand_b_row``)."""
    rows, seen, letters, suffix = [], set(), "", ""
    for key in keys:
        if key in seen:
            continue
        seen.add(key)
        if len(key) >= 3 and key.startswith("B\t"):
            if letters and key[3:] == suffix:
                letters += key[2]
                continue
            if letters:
                rows.append(f"b\t{letters}\t{suffix}")
            letters, suffix = key[2], key[3:]
        else:
            if letters:
                rows.append(f"b\t{letters}\t{suffix}")
                letters = ""
            rows.append(key)
    if letters:
        rows.append(f"b\t{letters}\t{suffix}")
    return rows


def expand_b_row(key: str, bits: str) -> dict:
    """A compact B row's key and fold as the B keys and answers it stands for."""
    fields = key.split("\t", 2)
    letters = fields[1] if len(fields) == 3 and fields[0] == "b" else ""
    if not letters or len(set(letters)) != len(letters) or not all("A" <= letter <= "Z" for letter in letters):
        raise GreedyLevelsError("Malformed B request row")
    if len(bits) != len(letters) or set(bits) - {"0", "1"}:
        raise GreedyLevelsError("Malformed B fold")
    return {f"B\t{letter}{fields[2]}": bit == "1" for letter, bit in zip(letters, bits)}


class _Cursor:
    """Forward reader of a pass's requests and fold, chunk by chunk."""

    def __init__(self, requests: Path, fold: Path):
        self.requests, self.fold = open(requests, encoding="ascii"), open(fold, encoding="ascii")
        self._next()

    def _next(self):
        line = self.requests.readline()
        self.row = line.rstrip("\n").split("\t", 1) if line else None

    def block(self, chunk: str) -> dict:
        out = {}
        while self.row is not None and self.row[0] <= chunk:
            value = self.fold.readline().rstrip("\n")
            if not value:       # a fold cut short: a missing answer is not a "no" (as mpgreedy)
                raise GreedyLevelsError("A fold has fewer rows than its requests")
            if self.row[0] == chunk:
                key = self.row[1]
                if key[0] == "b":
                    out.update(expand_b_row(key, value))
                else:
                    if key[0] == "B" and value not in ("0", "1"):
                        raise GreedyLevelsError("Malformed B fold")
                    out[key] = ([int(x) for x in value.split(",")] if key[0] == "A" else
                                value == "1" if key[0] == "B" else int(value))
            self._next()
        return out

    def close(self):
        self.requests.close()
        self.fold.close()


def write_stage_requests(chunks: list[tuple[str, Path]], profile, folder: Path, stage: str,
                         check: Callable[[], None]) -> tuple[Path, dict]:
    """The stage's request file (CHUNK<TAB>ROW, chunk order, ``compact_rows``) and floors."""
    previous = stages(profile["mismatches"])
    previous = previous if stage == "F" else previous[:previous.index(stage)]
    cursors = [_Cursor(folder / f"{s}.requests", folder / f"{s}.fold") for s in previous]
    path, floors = folder / f"{stage}.requests", {}
    try:
        with open(path.with_suffix(".partial"), "w", encoding="ascii", newline="\n") as out:
            for name, chunk_input in chunks:
                check()
                values = {}
                for cursor in cursors:
                    values.update(cursor.block(name))
                keys, chunk_floors = plan_chunk(read_chunk(chunk_input), profile, values, stage)
                floors.update(chunk_floors)
                for row in compact_rows(keys):
                    out.write(f"{name}\t{row}\n")
    finally:
        for cursor in cursors:
            cursor.close()
    path.with_suffix(".partial").replace(path)
    return path, floors


FRONTIER_MAX_THREADS = 256  # kaiju-frontier v4 refuses more


def part_pipeline(tool: str, frontier: str, engine_root: str, index: str, requests: Path, out: Path,
                  threads: int | None = None, prefetch: str | None = None) -> list[str]:
    """argv answering a whole pass with ONE part loaded (bash pipeline, pipefail).

    `threads`: the part's share of the job's threads, for a frontier v4 or v5 build, which
    answers the requests in that many threads, at most FRONTIER_MAX_THREADS (the same bytes); None for v3
    (one thread).
    `prefetch`: for a frontier v5 build, the index of the part that starts next, which the
    worker reads into the page cache once its own index is loaded (a hint: the answers are the same);
    None: nothing read ahead."""
    session = f"--session {shlex.quote(str(index))}"
    if threads is not None:
        if type(threads) is not int or threads < 1:
            raise GreedyLevelsError(f"Invalid frontier thread share: {threads!r}")
        # one part on a computer of more threads than the worker takes; the job was refused at its first pass
        session += f" {min(threads, FRONTIER_MAX_THREADS)}"
    if prefetch is not None:
        if not isinstance(prefetch, str) or not prefetch.startswith("/") or "\0" in prefetch:
            raise GreedyLevelsError(f"Invalid prefetch path: {prefetch!r}")
        session += f" --prefetch {shlex.quote(prefetch)}"
    command = (f"{shlex.quote(tool)} feed {shlex.quote(str(requests))} | "
               f"(cd {shlex.quote(engine_root)} && exec {shlex.quote(frontier)} {session}) | "
               f"{shlex.quote(tool)} fold --requests {shlex.quote(str(requests))} --out {shlex.quote(str(out))}")
    return ["/bin/bash", "-o", "pipefail", "-c", command]


def listing_pages(requests: Path, parts: list[str], first_page: int = 64, max_page: int = 4096) -> list[str]:
    """Further L pages of every listed word (CHUNK<TAB>KEY rows), from the first page's
    per-part interval sizes: the replay's own page sequence (skip += count, count doubles)."""
    totals = {}
    for part in parts:
        with open(requests, encoding="ascii") as keys, open(f"{requests}.{part}", encoding="ascii") as rows:
            for key, row in zip(keys, rows):
                e = row.split("\x1e")[0].split("\t")
                totals[key.rstrip("\n")] = max(totals.get(key.rstrip("\n"), 0), int(e[5]) - int(e[4]))
    pages = []
    for row, total in totals.items():
        chunk, _, word = row.split("\t")[:3]
        # mpgreedy: skip += count, then count = min(count * 2, max) — capped from the second
        # page on, so a first page above max/2 is followed by pages of max
        skip, count = first_page, min(first_page * 2, max_page)
        while skip < total:
            pages.append(f"{chunk}\tL\t{word}\t{skip}\t{count}")
            skip += count
            count = min(count * 2, max_page)
    return pages


def write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")
