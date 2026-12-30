"""Canonical ordinal IDs keep repeated user read names distinct.

FASTA/FASTQ preparation is streaming and does not change sequences seen by
Kaiju. Both mono and partition control runs must use these same temporary files.
"""

from dataclasses import dataclass
import gzip
from itertools import zip_longest
import json
from pathlib import Path
from typing import Callable, Iterator
import zlib


@dataclass(frozen=True)
class ReadRecord:
    header: str
    sequence: str


def normalized_name(header: str) -> str:
    end = len(header)
    for delimiter in " /\t\r":
        position = header.find(delimiter)
        if position >= 0:
            end = min(end, position)
    return header[:end]


def names_differ(first: str, second: str, number: int) -> str:
    """Why two mates do not go together. The message gave the number of the pair and nothing else; the names
    are what the user has to look at (an SRA file's «run.1.1» and «run.1.2» differ where Illumina's mates do not)."""
    def shown(header: str) -> str:
        name = normalized_name(header)
        return repr(name if len(name) <= 60 else name[:57] + "...")
    return (f"R1/R2 names differ at pair {number}: {shown(first)} and {shown(second)} "
            "(a name ends at its first space, tab or /)")


GZIP_MAGIC = b"\x1f\x8b"


# ASCII bytes that are not letters (Kaiju counts isascii() and isalpha()).
_NOT_LETTERS = bytes(code for code in range(128) if not chr(code).isalpha())


def ascii_letters(sequence: str) -> int:
    """The letters Kaiju counts in a read; translate is ~20x faster than a
    per-character loop on the usual pure-ASCII reads (speed)."""
    if sequence.isascii():
        return len(sequence.encode("ascii").translate(None, _NOT_LETTERS))
    return sum(c.isascii() and c.isalpha() for c in sequence)


def _open(path: Path, mode: str):
    # Content decides compression: a gzip named .fastq or .FQ.GZ is still gzip.
    with path.open("rb") as probe:
        compressed = probe.read(2) == GZIP_MAGIC
    if mode == "rb":
        return (gzip.open if compressed else open)(path, "rb")
    return (gzip.open if compressed else open)(path, "rt", encoding="utf-8")


class InputFormatError(ValueError):
    """A read file cannot be used; names which sample and file (R1/R2) it is."""

    def __init__(self, message: str, *, sample: int, role: str, file_name: str):
        super().__init__(message)
        self.sample, self.role, self.file_name = sample, role, file_name


def _first_undecodable_line(path: Path) -> int | None:
    # Error path only: text decoding is block-buffered, so rescan by line.
    with _open(path, "rb") as stream:
        for number, line in enumerate(stream, 1):
            try:
                line.decode("utf-8")
            except UnicodeDecodeError:
                return number
    return None


def read_records(path: str | Path) -> Iterator[ReadRecord]:
    path = Path(path)
    count = 0
    try:
        for record in _parse_records(path):
            count += 1
            yield record
    except UnicodeDecodeError as error:
        try:
            line = _first_undecodable_line(path)
        except (OSError, EOFError, zlib.error):
            line = None
        where = f" at line {line}" if line is not None else ""
        raise ValueError(f"Input {path.name} is not UTF-8 text{where}; "
                         "save it as plain ASCII/UTF-8 FASTA or FASTQ") from error
    except (gzip.BadGzipFile, EOFError, zlib.error) as error:
        raise ValueError(f"Input {path.name} is a damaged or truncated gzip file "
                         f"(after record {count})") from error


def _parse_records(path: Path) -> Iterator[ReadRecord]:
    with _open(path, "rt") as stream:
        first = stream.readline()
        while first and not first.strip():
            first = stream.readline()
        if not first:
            return
        if first.startswith(">"):
            header, sequence = first[1:].rstrip("\r\n"), []
            for line in stream:
                if line.startswith(">"):
                    yield ReadRecord(header, "".join(sequence))
                    header, sequence = line[1:].rstrip("\r\n"), []
                else:
                    sequence.append(line.rstrip("\r\n"))
            yield ReadRecord(header, "".join(sequence))
        elif first.startswith("@"):
            while first:
                if not first.strip():
                    # Kaiju skips blank lines where a header is expected.
                    first = stream.readline()
                    continue
                if not first.startswith("@"):
                    raise ValueError("FASTQ header must start with @")
                sequence, plus, quality = stream.readline(), stream.readline(), stream.readline()
                if not plus.startswith("+") or not quality:
                    raise ValueError("Incomplete four-line FASTQ record")
                sequence, quality = sequence.rstrip("\r\n"), quality.rstrip("\r\n")
                if len(sequence) != len(quality):
                    raise ValueError("FASTQ sequence/quality length mismatch")
                yield ReadRecord(first[1:].rstrip("\r\n"), sequence)
                first = stream.readline()
        else:
            raise ValueError("Input must be FASTA or four-line FASTQ")


def canonicalize(reads: str | Path, *, destination: str | Path,
                 metadata: str | Path, reads2: str | Path | None = None,
                 destination2: str | Path | None = None,
                 check_cancelled: Callable[[], None] | None = None) -> int:
    return canonicalize_samples([(reads, reads2)], destination=destination, metadata=metadata,
                                destination2=destination2, check_cancelled=check_cancelled)[0]


def canonicalize_samples(samples: list[tuple[str | Path, str | Path | None]], *, destination: str | Path,
                         metadata: str | Path, destination2: str | Path | None = None,
                         check_cancelled: Callable[[], None] | None = None) -> list[int]:
    """One canonical stream for one or several samples (a batch).

    Ordinals continue across samples, so every object stays distinct and
    each database part is searched once for the whole batch. Kaiju classifies
    every read or pair on its own; a batch therefore cannot change any
    object's answer. Batch metadata adds the 1-based ``sample`` of each object.
    """
    if not samples:
        raise ValueError("At least one sample is required")
    paired = samples[0][1] is not None
    if any((second is not None) != paired for _, second in samples):
        raise ValueError("All samples of a batch must be single-end, or all paired-end")
    if paired != (destination2 is not None):
        raise ValueError("Paired input and output must both be supplied")
    outputs = [Path(destination), Path(metadata)]
    if destination2 is not None:
        outputs.append(Path(destination2))
    if len({path.resolve() for path in outputs}) != len(outputs):
        raise ValueError("Canonical output paths must be distinct")
    if any(path.exists() for path in outputs):
        raise FileExistsError("Canonical input output already exists")
    for path in outputs:
        path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    counts = []
    batch = len(samples) > 1
    second_stream = None
    try:
        with Path(destination).open("w", encoding="utf-8", newline="\n") as out, \
                Path(metadata).open("w", encoding="utf-8", newline="\n") as meta:
            if destination2 is not None:
                second_stream = Path(destination2).open("w", encoding="utf-8", newline="\n")
            for sample, (reads, reads2) in enumerate(samples, 1):
                where = f"sample {sample}: " if batch else ""

                def records(path, role, sample=sample):
                    try:
                        yield from read_records(path)
                    except InputFormatError:
                        raise
                    except ValueError as error:
                        raise InputFormatError(str(error), sample=sample, role=role,
                                               file_name=Path(path).name) from error

                pairs = (zip_longest(records(reads, "R1"), records(reads2, "R2")) if reads2 is not None
                         else ((record, None) for record in records(reads, "R1")))
                start = count
                for local, (first, second) in enumerate(pairs, 1):
                    count += 1
                    if check_cancelled is not None:
                        check_cancelled()
                    if first is None or (reads2 is not None and second is None):
                        raise ValueError(where + "R1/R2 object counts differ")
                    if second is not None and normalized_name(first.header) != normalized_name(second.header):
                        raise ValueError(where + names_differ(first.header, second.header, local))
                    object_id = f"mp{count:012d}"
                    out.write(f">{object_id}\n{first.sequence}\n")
                    if second is not None:
                        second_stream.write(f">{object_id}\n{second.sequence}\n")
                    first_length = ascii_letters(first.sequence)
                    # Match Kaiju's two divisions followed by addition for pairs;
                    # (len1 + len2) / 3 can round differently at an E-value boundary.
                    query_length = first_length / 3.0
                    if second is not None:
                        query_length += ascii_letters(second.sequence) / 3.0
                    # Original headers may contain tabs: JSON keeps mapping unambiguous.
                    row = {"id": object_id, "ordinal": count, "header1": first.header,
                           "header2": second.header if second is not None else None,
                           "query_length": query_length}
                    if batch:
                        row["sample"] = sample
                    meta.write(json.dumps(row, ensure_ascii=False) + "\n")
                counts.append(count - start)
        return counts
    except Exception:
        if second_stream is not None:
            second_stream.close()
        for path in outputs:
            if path.exists():
                path.unlink()
        raise
    finally:
        if second_stream is not None:
            second_stream.close()
