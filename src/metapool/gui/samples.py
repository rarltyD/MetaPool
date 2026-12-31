"""Samples of one analysis, without Tk: read files found in a folder, R1/R2
mates paired by their common name, and distinct labels.

Pairing only looks at file names; the reads themselves are checked later, as
for any sample (R1/R2 names and counts must agree while the input is prepared).
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import re

READ_SUFFIXES = (".fastq.gz", ".fq.gz", ".fasta.gz", ".fa.gz", ".fna.gz",
                 ".fastq", ".fq", ".fasta", ".fa", ".fna")
# sample_R1, sample_1, sample.R1, sample-R2, Illumina's sample_S1_L001_R1_001 and our own sample_R1.clean and sample_R1.trimmed.
_MATE = re.compile(r"(?P<stem>.+?)(?P<sep>[._-])(?P<tag>[Rr]?)(?P<mate>[12])(?P<tail>[._-]\d{3}|\.clean|\.host|\.trimmed)?")


def split_suffix(name: str) -> tuple[str, str] | None:
    """(base, suffix) of a read file name, or None for other files."""
    lowered = name.lower()
    for suffix in READ_SUFFIXES:
        if lowered.endswith(suffix) and len(name) > len(suffix):
            return name[:-len(suffix)], name[-len(suffix):]
    return None


def read_files(folder: str | Path) -> list[Path]:
    """FASTA/FASTQ files (also .gz) directly in folder, in name order."""
    return sorted((path for path in Path(folder).iterdir()
                   if path.is_file() and split_suffix(path.name) is not None), key=lambda path: path.name.lower())


def pair_by_common_name(paths: list[Path]) -> tuple[list[tuple[Path, Path]], list[tuple[Path, str]], list[str]]:
    """(pairs, singles, pair labels): R1/R2 pairs whose names differ only by the
    mate number, with their common name as the label, and the other files as
    single-end samples (path, label), each in name order."""
    mates: dict[tuple, list[tuple[str, str, Path]]] = {}
    singles: list[tuple[Path, str]] = []
    for path in paths:
        parts = split_suffix(path.name)
        if parts is None:
            continue
        base, suffix = parts
        match = _MATE.fullmatch(base)
        if match is None:
            singles.append((path, base))
            continue
        key = (match["stem"], match["sep"], match["tag"].upper(), match["tail"] or "", suffix.lower())
        mates.setdefault(key, []).append((match["mate"], match["tag"] + suffix, path))
    pairs = []
    for key, files in mates.items():
        # S_R1.fq and S_r1.fq are two files on Linux: then the letters must be the same in both mates
        exact = len({mate for mate, _, _ in files}) < len(files)
        groups: dict[str, dict[str, Path]] = {}
        for mate, letters, path in files:
            groups.setdefault(letters if exact else "", {})[mate] = path
        for found in groups.values():
            if set(found) == {"1", "2"}:
                pairs.append((found["1"], found["2"], key[0] + (key[3] if key[3] == ".host" else "")))      # the reads of the host itself
            else:
                singles.extend((path, split_suffix(path.name)[0]) for path in found.values())
    pairs.sort(key=lambda pair: pair[0].name.lower())
    singles.sort(key=lambda single: single[0].name.lower())
    return [(first, second) for first, second, _ in pairs], singles, [label for _, _, label in pairs]


def unique_labels(labels: list[str]) -> list[str]:
    """Distinct labels for the tables and Krona: equal ones get (2), (3)…
    (two folders with reads_1.fq.gz each must not give two identical columns)."""
    return numbered([" ".join(str(label).split())[:190] or "sample" for label in labels])


def numbered(names: list[str], same: Callable[[str], str] = str) -> list[str]:
    """The names, all different: one that was there before gets (2), (3)…, the first of them that no other has (of
    «S», «S (2)» and «S» the last one becomes «S (3)»). `same`: what makes two names one."""
    taken, count, result = {same(name) for name in names}, {}, []
    for name in names:
        number, new = count.get(same(name), 0) + 1, name
        if number > 1:
            while same(new := f"{name} ({number})") in taken:
                number += 1
            taken.add(same(new))
        count[same(name)] = number
        result.append(new)
    return result
