"""The samples of an analysis: the table they may be given in, and what must be true of them together.

The table has a line of titles, sample, reads1, reads2, group, run, control (the last three may be missing; control: yes
for a negative control), and a line for every sample. By the country and by what was chosen Excel parts the cells with
tabs, semicolons or commas and writes UTF-8, UTF-16 or the letters of that Windows: all of these are read.
"""

from __future__ import annotations

from collections.abc import Callable
import csv
from dataclasses import replace
import os
from pathlib import Path
import re

from metapool.genus.route import Sample
from metapool.genus.words import GenusError

TITLES = ("sample", "reads1", "reads2", "group", "run", "control")
YES, NO = {"yes", "1", "true", "control", "negative"}, {"", "no", "0", "false"}


def lines(table: Path) -> tuple[list[str], list[dict[str, str]]]:
    """(the titles of a table, the cells of each line by their titles)."""
    try:
        text = _letters(table.read_bytes())
    except (OSError, UnicodeDecodeError):
        raise GenusError("The table of samples cannot be read: {file}. Save it as text in UTF-8", file=str(table)) from None
    kept = [line for line in text.splitlines() if line.strip()]
    while kept and kept[0].startswith("#"):  # remarks stand above the titles; below them «#1» is the name of a sample
        kept.pop(0)
    between = max("\t;,", key=kept[0].count) if kept else "\t"
    rows = [[cell.strip() for cell in row] for row in csv.reader(kept, delimiter=between)]
    if len(rows) != len(kept):
        # A quotation mark that is never closed: the reader joins the lines after it into one row, and those
        # samples would be left out of the analysis without a word.
        raise GenusError("A quotation mark in the table of samples is never closed: {file}", file=str(table))
    titles = [title.lower() for title in rows[0]] if rows else []
    while titles and not titles[-1]:
        titles.pop()
    if "sample" not in titles or set(titles) - set(TITLES) or len(set(titles)) < len(titles) or len(rows) < 2:
        raise GenusError("The table of samples begins with a line of titles: {titles}. After it, a line for every sample", titles=", ".join(TITLES))
    found = []
    for row in rows[1:]:
        cells = {title: cell if title.startswith("reads") else " ".join(cell.split()) for title, cell in zip(titles, row)}
        if any(row[len(titles):]) or not cells.get("sample") or cells.get("control", "").lower() not in YES | NO:
            raise _wrong(row)
        found.append(cells)
    return titles, found


def _letters(data: bytes) -> str:
    if data[:4] == b"PK\x03\x04":
        raise GenusError("This is a workbook of Excel, not a table as text. Save it in Excel as «CSV UTF-8» and choose that file")
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        if os.name != "nt":
            raise
        return data.decode("mbcs", "strict")  # the letters of this Windows


def _wrong(row: list[str]) -> GenusError:
    return GenusError("This line of the table of samples is not as its titles say: {line}", line=" | ".join(row)[:200])


def read(table: Path, form: Callable[[str], Path] = Path) -> list[Sample]:
    """The samples of a table; `form` makes a path of a cell. A path without a folder is beside the table."""
    found = []
    for cells in lines(table)[1]:
        if not cells.get("reads1"):
            raise _wrong(list(cells.values()))
        files, given = located([cells[key] for key in ("reads1", "reads2") if cells.get(key)], form, table.parent)
        found.append(Sample(cells["sample"], files, given=given, **_marks(cells)))
    return found


def _marks(cells: dict[str, str]) -> dict:
    marks = {key: cells[key] for key in ("group", "run") if key in cells}
    return {**marks, "control": cells["control"].lower() in YES} if "control" in cells else marks


def marked(table: Path, known: list[Sample]) -> tuple[list[Sample], int]:
    """The known samples with the group, the run and the control that a table without files gives them by their names, and
    how many of them it names. It may name others too: the table of a whole study does."""
    marks = {}
    for cells in lines(table)[1]:
        if marks.setdefault(cells["sample"], _marks(cells)) != _marks(cells):
            raise GenusError("Two samples have one name: {names}", names=[cells["sample"]])
    named = sum(sample.label in marks for sample in known)
    if not named:
        raise GenusError("The table names none of the samples in the list. Its column «sample» must have their names")
    return [replace(sample, **marks.get(sample.label, {})) for sample in known], named


def located(texts: list[str], form: Callable[[str], Path], folder: Path) -> tuple[tuple[Path, ...], tuple[str, ...]]:
    """(the files of a sample, their paths as they were typed); a path without a folder is in `folder`."""
    files = [folder.absolute() / form(text) for text in texts]
    return tuple(files), tuple(text if form(text).is_absolute() else str(path) for text, path in zip(texts, files))


def write(path: Path, samples: list[Sample]) -> None:
    """The same table, with tabs, in UTF-8."""
    with path.open("w", encoding="utf-8", newline="") as out:
        table = csv.writer(out, delimiter="\t", lineterminator="\n")
        table.writerow(TITLES)
        table.writerows((sample.label, *(sample.given + ("",))[:2], sample.group, sample.run, "yes" if sample.control else "")
                        for sample in samples)


def label(name: str) -> str:
    """The name of a sample by the common name of its files: without the number and the lane Illumina's software adds."""
    return re.sub(r"_S\d+(_L\d{3})?$", "", name) or name


def checked(samples: list[Sample]) -> list[Sample]:
    """The samples, when one analysis can be made of them."""
    seen: set = set()
    for sample in samples:
        for path, given in zip(sample.files, sample.given):
            if not path.is_file():
                raise GenusError("There is no file {file}", file=given)
            # Two names of one file (hard links) resolve apart, and the same reads would be counted twice. Where
            # the file system gives no number of its own (0), there is nothing to tell them by.
            about = path.stat()
            marks = {path.resolve()} | ({(about.st_dev, about.st_ino)} if about.st_ino else set())
            if seen & marks:
                raise GenusError("One file is given twice: {file}", file=given)
            seen |= marks
    labels = [sample.label for sample in samples]
    twice = sorted({label for label in labels if labels.count(label) > 1})
    if twice:
        raise GenusError("Two samples have one name: {names}", names=twice)
    if not all(labels):
        raise GenusError("A sample has no name")
    if len({len(sample.files) for sample in samples}) > 1:
        raise GenusError("Samples with two files of reads and samples with one cannot be analysed together")
    if all(sample.control for sample in samples):
        raise GenusError("There are only negative controls: an analysis needs a sample")
    return samples
