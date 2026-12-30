"""Compare a finished MetaPool result with another Kaiju output file.

The other file is usually a monolithic Kaiju run of the same sample (often only
kaiju.out, 3 or more columns). Two checks:

* per read: status, taxid and — when both files carry it — the 4th column
  (MEM match length / Greedy score); reads missing on either side are counted;
* per rank: kaiju2table of the other file is built with the SAME taxonomy as
  the MetaPool result, and every (taxon id, name) → reads row is compared.

Every line of the other file is checked; a malformed line stops the comparison
with its line number (nothing is skipped silently).
"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager, suppress
import gzip
import shutil
from pathlib import Path
from typing import Callable, Iterator
import zlib

from metapool.core.files import rename_new, staging_directory

EXAMPLES = 20


class CompareError(ValueError):
    pass


def _open_text(path: Path):
    return gzip.open(path, "rt", encoding="utf-8", errors="strict", newline="\n") if path.suffix == ".gz" \
        else path.open("r", encoding="utf-8", errors="strict", newline="\n")


def read_kaiju_out(path: Path, check: Callable[[], None] = lambda: None):
    """{read name: [(status, taxid, metric or None), ...]}, and whether any line had a 4th column.

    Kaiju keeps reads that share a name (each its own line); they are kept as a
    group and compared as a group, since line order differs between runs."""
    rows, has_metric = {}, False
    try:
        with _open_text(Path(path)) as stream:
            for number, line in enumerate(stream, 1):
                if number % 65536 == 0:
                    check()
                # Kaiju ends every record with a newline. A last line without one is a cut file (a full
                # disk exits 0), and a record cut inside its length would be compared as a shorter match:
                # our own reader refuses such an output, and so does a comparison with one.
                if not line.endswith("\n"):
                    raise CompareError(f"{Path(path).name}, line {number}: the record is not ended; the file was cut")
                line = line.rstrip("\n").rstrip("\r")
                if not line:
                    continue
                fields = line.split("\t")
                if len(fields) < 3 or fields[0] not in ("C", "U") or not fields[1]:
                    raise CompareError(f"{Path(path).name}, line {number}: not a Kaiju output line")
                try:
                    taxid = int(fields[2])
                    metric = int(fields[3]) if fields[0] == "C" and len(fields) > 3 and fields[3] else None
                except ValueError:
                    raise CompareError(f"{Path(path).name}, line {number}: taxid or length is not a number") from None
                if fields[0] == "U" and taxid != 0:
                    raise CompareError(f"{Path(path).name}, line {number}: unclassified read with a taxid")
                has_metric = has_metric or metric is not None
                rows.setdefault(fields[1], []).append((fields[0], taxid, metric))
    except UnicodeDecodeError as error:
        raise CompareError(f"{Path(path).name} is not UTF-8 text: {error}") from None
    return rows, has_metric


def _without_the_same(mine: list, other: list, key: Callable) -> tuple[list, list]:
    """What is left of two groups of reads that share a name once the rows both of them have are paired off."""
    shared = Counter(map(key, mine)) & Counter(map(key, other))

    def rest(rows):
        left, kept = shared.copy(), []
        for row in rows:
            if left[key(row)]:
                left[key(row)] -= 1
            else:
                kept.append(row)
        return kept
    return rest(mine), rest(other)


def compare_reads(ours: dict, theirs: dict, *, metric: bool) -> dict:
    """Per read name. Of the reads that share a name the same rows are paired off first, and only what is left
    is compared, after sorting: else a row that one side lacks would shift the others against each other."""
    def key(row):
        return (row[0], row[1], (row[2] or 0) if metric else 0)

    only_ours = only_theirs = status = taxid = length = 0
    missing_ours, missing_theirs, examples = [], [], []
    for name in ours.keys() | theirs.keys():
        mine, other = ours.get(name, []), theirs.get(name, [])
        if len(mine) > 1 or len(other) > 1:
            mine, other = (sorted(rows, key=key) for rows in _without_the_same(mine, other, key))
        if len(mine) > len(other):
            only_ours += len(mine) - len(other)
            if len(missing_theirs) < EXAMPLES:
                missing_theirs.append(name)
        elif len(other) > len(mine):
            only_theirs += len(other) - len(mine)
            if len(missing_ours) < EXAMPLES:
                missing_ours.append(name)
        for (s1, t1, m1), (s2, t2, m2) in zip(mine, other):
            kind = ("status" if s1 != s2 else "taxid" if t1 != t2 else
                    "length" if metric and s1 == "C" and m1 != m2 else None)
            if kind is None:
                continue
            status += kind == "status"
            taxid += kind == "taxid"
            length += kind == "length"
            if len(examples) < EXAMPLES:
                examples.append({"read": name, "kind": kind, "metapool": [s1, t1, m1], "other": [s2, t2, m2]})

    def count(rows, wanted=None):
        return sum(1 for group in rows.values() for row in group if wanted is None or row[0] == wanted)

    return {"reads_metapool": count(ours), "reads_other": count(theirs),
            "classified_metapool": count(ours, "C"), "classified_other": count(theirs, "C"),
            "shared_names": sum(len(group) > 1 for group in ours.values()),
            "only_in_metapool": only_ours, "only_in_other": only_theirs,
            "missing_examples": {"metapool": missing_theirs, "other": missing_ours},
            "status_differences": status, "taxid_differences": taxid,
            "length_compared": metric, "length_differences": length, "examples": examples,
            "equal": not (only_ours or only_theirs or status or taxid or length)}


def read_summary(path: Path) -> dict:
    """kaiju2table rows as {(taxon_id, taxon_name): reads}; the file column is ignored."""
    rows = {}
    with Path(path).open(encoding="utf-8", errors="replace") as stream:
        header = stream.readline().rstrip("\n").split("\t")
        if header[:5] != ["file", "percent", "reads", "taxon_id", "taxon_name"]:
            raise CompareError(f"{Path(path).name} is not a kaiju2table summary")
        for line in stream:
            fields = line.rstrip("\n").split("\t")
            if len(fields) >= 5:
                key = (fields[3], fields[4])
                rows[key] = rows.get(key, 0) + int(fields[2])
    return rows


def compare_tables(ours: dict, theirs: dict) -> dict:
    keys = sorted(set(ours) | set(theirs), key=lambda key: (-max(ours.get(key, 0), theirs.get(key, 0)), key))
    different = [{"taxon_id": key[0], "taxon_name": key[1], "metapool": ours.get(key, 0), "other": theirs.get(key, 0)}
                 for key in keys if ours.get(key, 0) != theirs.get(key, 0)]
    return {"rows_metapool": len(ours), "rows_other": len(theirs), "different_rows": len(different),
            "examples": different[:EXAMPLES], "equal": not different}


@contextmanager
def comparison_folder(run: Path, name: str) -> Iterator[Path]:
    """Where one comparison works: a folder of its own, for two windows may compare a result with the same file at once. What it made takes
    the place of the last comparison with that file; one that failed leaves nothing (the copy of the other output can be large)."""
    folder = run / "comparisons" / name
    work = staging_directory(folder.parent, f".{name}-")
    try:
        yield work
        (work / "other.kaiju.out").unlink(missing_ok=True)      # the tables stay
        shutil.rmtree(folder, ignore_errors=True)
        with suppress(FileExistsError):     # another one with the same file ended in this very instant: the same tables
            rename_new(work, folder)
    finally:
        shutil.rmtree(work, ignore_errors=True)     # nothing is there once it has its name


def compare_with_other(*, ours_kaiju: Path, other: Path, work: Path, nodes: Path, names: Path, kaiju2table: Path,
                       ranks, run_tool: Callable[[list], None], check: Callable[[], None] = lambda: None) -> dict:
    """ours_kaiju is the result's kaiju/ folder (kaiju.out and summary_<rank>.tsv)."""
    work.mkdir(parents=True, exist_ok=True)
    plain = work / "other.kaiju.out"
    try:
        with _open_text(Path(other)) as source, plain.open("w", encoding="utf-8", newline="\n") as target:
            shutil.copyfileobj(source, target)
    except UnicodeDecodeError as error:
        raise CompareError(f"{Path(other).name} is not UTF-8 text: {error}") from None
    except (EOFError, gzip.BadGzipFile, zlib.error) as error:  # cut short, or not a gzip file at all
        raise CompareError(f"{Path(other).name} is damaged or not a gzip file: {error}") from None
    ours, ours_metric = read_kaiju_out(ours_kaiju / "kaiju.out", check)
    theirs, theirs_metric = read_kaiju_out(plain, check)
    reads = compare_reads(ours, theirs, metric=ours_metric and theirs_metric)
    del ours, theirs
    tables = {}
    for rank in ranks:
        check()
        table = work / f"other_summary_{rank}.tsv"
        run_tool([str(kaiju2table), "-t", str(nodes), "-n", str(names), "-r", rank, "-o", str(table), str(plain)])
        tables[rank] = compare_tables(read_summary(ours_kaiju / f"summary_{rank}.tsv"), read_summary(table))
    return {"schema_version": 1, "reads": reads, "ranks": tables,
            "equal": reads["equal"] and all(table["equal"] for table in tables.values())}
