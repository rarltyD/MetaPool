"""Strict parser for the normal DNA Kaiju -v output contract.

The third field already contains Kaiju's own LCA. Diagnostic accession/taxid
lists must never be used to reconstruct it. Protein mode has a different output
path in the audited 1.10.3 code and is deliberately unsupported here.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Iterator


class OutputError(ValueError):
    pass


@dataclass(frozen=True)
class LocalResult:
    object_id: str
    status: str
    taxid: int
    metric: int

    def fields(self) -> tuple[str, int, int]:
        return self.status, self.taxid, self.metric

    def tsv(self) -> str:
        if self.status == "U":
            return f"U\t{self.object_id}\t0\n"
        return f"C\t{self.object_id}\t{self.taxid}\t{self.metric}\n"


def parse_line(line: str, *, source: str = "output", number: int = 0) -> LocalResult:
    cols = line.rstrip("\r\n").split("\t")
    where = f"{source}:{number}"
    if len(cols) < 3 or cols[0] not in {"C", "U"} or not cols[1]:
        raise OutputError(f"{where}: malformed Kaiju record")
    try:
        taxid = int(cols[2])
    except ValueError as error:
        raise OutputError(f"{where}: invalid taxid") from error
    if taxid < 0:
        raise OutputError(f"{where}: negative taxid")
    if cols[0] == "U":
        if taxid != 0:
            raise OutputError(f"{where}: unclassified record has nonzero taxid")
        return LocalResult(cols[1], "U", 0, 0)
    if len(cols) < 4 or taxid == 0:
        raise OutputError(f"{where}: classified record requires -v metric and positive taxid")
    try:
        metric = int(cols[3])
    except ValueError as error:
        raise OutputError(f"{where}: invalid integer score/length") from error
    if metric < 1:
        raise OutputError(f"{where}: nonpositive classified score/length")
    return LocalResult(cols[1], "C", taxid, metric)


def parse_results(path: str | Path) -> Iterator[LocalResult]:
    with Path(path).open("r", encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            # Kaiju, mpmem and MetaPool end every record with a newline. A last line
            # without one is a cut output (a full disk exits 0), never a result.
            if not line.endswith("\n"):
                raise OutputError(f"{path}:{number}: record is not terminated; the output was cut")
            yield parse_line(line, source=str(path), number=number)
