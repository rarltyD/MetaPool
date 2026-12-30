"""Read records with their exact bytes, by MetaPool's input rules (runtime/input.py).

A record is what MetaCleaner either keeps or removes whole: a FASTQ record is
its four lines as they are in the file; a FASTA record is its header line and
all its sequence lines. Blank lines where a header is expected are skipped (as
Kaiju does); a gzip is recognised by its content, not its name. The text must be
UTF-8, like every MetaPool input.
"""

from __future__ import annotations

from dataclasses import dataclass
import gzip
from pathlib import Path
from typing import Iterator
import zlib

from metapool.runtime.input import _open


@dataclass(frozen=True)
class RawRecord:
    raw: bytes          # the record's bytes as in the file (ends with a newline)
    sequence: str
    quality: str | None  # None for FASTA


def _text(line: bytes, path: Path, number: int) -> str:
    try:
        return line.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"Input {path.name} is not UTF-8 text at line {number}; "
                         "save it as plain ASCII/UTF-8 FASTA or FASTQ") from None


def _ended(line: bytes) -> bytes:
    return line if line.endswith(b"\n") else line + b"\n"


def raw_records(path: str | Path) -> Iterator[RawRecord]:
    path = Path(path)
    count = 0
    try:
        with _open(path, "rb") as stream:
            number = 0

            def next_line() -> bytes:
                nonlocal number
                line = stream.readline()
                if line:
                    number += 1
                return line

            first = next_line()
            while first and not first.strip():
                first = next_line()
            if not first:
                return
            if first.startswith(b">"):
                header, lines = first, []
                for line in iter(next_line, b""):
                    _text(line, path, number)
                    if line.startswith(b">"):
                        count += 1
                        yield _fasta(header, lines, path, number)
                        header, lines = line, []
                    else:
                        lines.append(line)
                count += 1
                yield _fasta(header, lines, path, number)
            elif first.startswith(b"@"):
                while first:
                    if not first.strip():
                        first = next_line()
                        continue
                    _text(first, path, number)
                    if not first.startswith(b"@"):
                        raise ValueError(f"Input {path.name}: FASTQ header must start with @ (line {number})")
                    sequence, plus, quality = next_line(), next_line(), next_line()
                    if not plus.startswith(b"+") or not quality:
                        raise ValueError(f"Input {path.name}: incomplete four-line FASTQ record (line {number})")
                    seq = _text(sequence, path, number).rstrip("\r\n")
                    qual = _text(quality, path, number).rstrip("\r\n")
                    if len(seq) != len(qual):
                        raise ValueError(f"Input {path.name}: FASTQ sequence/quality length mismatch (line {number})")
                    count += 1
                    yield RawRecord(first + sequence + plus + _ended(quality), seq, qual)
                    first = next_line()
            else:
                raise ValueError(f"Input {path.name} must be FASTA or four-line FASTQ")
    except (gzip.BadGzipFile, EOFError, zlib.error) as error:
        raise ValueError(f"Input {path.name} is a damaged or truncated gzip file (after record {count})") from error


def _fasta(header: bytes, lines: list[bytes], path: Path, number: int) -> RawRecord:
    _text(header, path, number)
    sequence = "".join(line.decode("utf-8").rstrip("\r\n") for line in lines)
    raw = _ended(header) + b"".join(_ended(line) if index == len(lines) - 1 else line
                                    for index, line in enumerate(lines))
    return RawRecord(raw, sequence, None)
