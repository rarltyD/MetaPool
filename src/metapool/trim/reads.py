"""FASTQ files read beside fastp: every record counted by MetaPool's own rules, and the file's SHA-256 taken of the same bytes.

fastp takes a record cut short, qualities of another length, two files with different numbers of reads and a cut or damaged
block of a BGZF archive for the end of the reads: it keeps what it has read and ends with exit code 0. Nor does it compare the
names of mates. So each file is read here as well, whole, and fastp must have read what is in it.

Lines are taken by the hundred thousand, not one by one: a file of ten million reads takes half a minute. The tasks can run in
processes of their own (runtime/helpers.py).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
import hashlib
from pathlib import Path
import re
from typing import NamedTuple
import zlib

from metapool.core.words import SaidError

GZIP = b"\x1f\x8b"
BLOCK = 1 << 20         # bytes of the file read at once
MOST = 1 << 24          # bytes of text unpacked at once: one letter over and over packs a thousand times
GROUP = 100_000         # records whose names make one sum, compared with the mates'
LOOK = 250_000          # records looked at before the work
RUN = b"G" * 10         # at the end of a read: what a sequencer of two colours writes where it saw nothing
LETTERS = bytes([*range(65, 91), *range(97, 123)]) + b".-*"
SIGNS = bytes(range(33, 127))                                  # of qualities
_REST = re.compile(rb"[ /\t][^\n]*")     # a name ends at its first space, tab or / (runtime/input.py)


class TrimError(SaidError):
    """Reads that cannot be trimmed, or a trimming that did not come out right."""


class Records(NamedTuple):
    """Whole records, their lines without the ends of line."""
    names: list[bytes]
    letters: list[bytes]
    qualities: list[bytes]
    lengths: list[int]


def _texts(path: Path, digest, check: Callable[[], None]) -> Iterator[bytes]:
    """The text of a file, piece by piece; what stands on the disk goes into `digest`. A gzip is told by its content, not its name."""
    with path.open("rb", buffering=0) as stream:
        raw = stream.read(BLOCK)
        packed, member = raw.startswith(GZIP), None
        while raw:
            check()
            digest.update(raw)
            if not packed:
                yield raw
            while packed and raw:
                member = member or zlib.decompressobj(31)
                text = member.decompress(raw, MOST)
                raw = member.unused_data if member.eof else member.unconsumed_tail
                if member.eof:
                    member = None       # an archive may be several, one behind the other
                if text:
                    yield text
            raw = stream.read(BLOCK)
        if member is not None:
            text = member.flush()
            if not member.eof:
                raise EOFError
            if text:
                yield text


def records(path: Path, digest=None, check: Callable[[], None] = lambda: None) -> Iterator[Records]:
    """All records of a FASTQ file, many at a time. Blank lines before a record are skipped, as Kaiju does; anything else that is
    not a record of four lines is refused. So are the line ends of Windows: where such a pair of signs ends at the end of one of
    fastp's buffers (8 MiB) it takes the second for an empty line, and the rest of the file for no reads."""
    path = Path(path)
    lines, tail, before, odd = [], b"", 0, False
    try:
        for text in _texts(path, digest or hashlib.sha256(), check):
            text = tail + text
            odd = b"\r" in text or odd and bool(lines)      # in this piece, or in the lines left of the last one
            new = text.split(b"\n")
            tail = new.pop()
            lines = lines + new if lines else new
            found, lines = _taken(lines, path, before, odd)
            if found.names:
                before += len(found.names)
                yield found
    except (EOFError, zlib.error):
        raise TrimError("{file} is damaged or cut short: its archive cannot be read further than read {number}. Copy it from its "
                        "source again", file=path.name, number=before) from None
    if tail:                                    # the last line has no end of line
        found, lines = _taken([*lines, tail], path, before, odd)
        if found.names:
            before += len(found.names)
            yield found
    if any(line.strip() for line in lines):
        raise TrimError("{file} ends in the middle of read {number}: the file is cut short. Copy it from its source again",
                        file=path.name, number=before + 1)


def _taken(lines: list[bytes], path: Path, before: int, odd: bool) -> tuple[Records, list[bytes]]:
    """The whole records at the beginning of the lines, and the lines left. `before`: how many records came before them; `odd`: there
    may be a carriage return in them."""
    whole = len(lines) // 4 * 4
    names, letters, plus, qualities = (lines[place:whole:4] for place in range(4))
    lengths = list(map(len, letters))
    if (not odd and {name[:1] for name in names} <= {b"@"} and {line[:1] for line in plus} <= {b"+"} and lengths == list(map(len, qualities))
            and not b"".join(letters).translate(None, LETTERS) and not b"".join(qualities).translate(None, SIGNS)):
        return Records(names, letters, qualities, lengths), lines[whole:]
    return _one_by_one(lines, path, before)     # blank lines, or a fault to be told


def _one_by_one(lines: list[bytes], path: Path, before: int) -> tuple[Records, list[bytes]]:
    found, at = Records([], [], [], []), 0
    while at < len(lines):
        if not lines[at].strip():
            at += 1
            continue
        number = before + len(found.names) + 1
        if not lines[at].startswith(b"@"):
            if lines[at].startswith(b">") and number == 1:
                raise TrimError("{file} is FASTA: it has no qualities to trim by. Trimming is for the FASTQ files of a sequencer", file=path.name)
            if number == 1:
                raise TrimError("{file} is not a FASTQ file", file=path.name)
            raise TrimError("{file} is not FASTQ at read {number}: its line does not begin with @", file=path.name, number=number)
        if len(lines) - at < 4:
            break
        name, letters, plus, quality = record = lines[at:at + 4]
        if any(b"\r" in line for line in record):
            raise TrimError("{file} has the line ends of Windows (read {number}), and fastp can lose its place in such a file. Take the file as the sequencer gave it",
                            file=path.name, number=number)
        if not plus.startswith(b"+"):
            raise TrimError("{file} is damaged at read {number}: its third line does not begin with +", file=path.name, number=number)
        if len(letters) != len(quality):
            raise TrimError("{file} is damaged at read {number}: it has {letters} letters and {qualities} qualities", file=path.name,
                            number=number, letters=len(letters), qualities=len(quality))
        if letters.translate(None, LETTERS) or quality.translate(None, SIGNS):
            raise TrimError("{file} is damaged at read {number}: it has signs that are neither letters nor qualities", file=path.name, number=number)
        for column, value in zip(found, (name, letters, quality, len(letters))):
            column.append(value)
        at += 4
    return found, lines[at:]


def look(path: str | Path, marks: Sequence[bytes] = (), check: Callable[[], None] = lambda: None) -> dict:
    """The first reads of a file: how many hold each of the `marks`, how many end in a run of G, how long they are and which signs
    their qualities have. What to cut is decided by it, and a file that is no FASTQ is found before the work."""
    path, seen, runs, longest, signs = Path(path), 0, 0, 0, b""
    found = [0] * len(marks)
    for some in records(path, check=check):
        letters = some.letters[:LOOK - seen]
        for place, mark in enumerate(marks):
            found[place] += sum(mark in one for one in letters)
        runs += sum(one.endswith(RUN) for one in letters)
        signs += bytes(set(b"".join(some.qualities[:len(letters)]).translate(None, signs)))
        longest = max(longest, max(map(len, letters)))
        seen += len(letters)
        if seen >= LOOK:
            break
    if not seen:
        raise TrimError("{file} holds no reads", file=path.name)
    return {"reads": seen, "marks": found, "poly_g": runs, "longest": longest, "lowest": min(signs, default=0), "highest": max(signs, default=0)}


def tally(path: str | Path, check: Callable[[], None] = lambda: None) -> dict:
    """The whole file: its SHA-256, its records and letters, and sums of its names, one for every GROUP records (two files whose
    sums are the same hold the same reads in the same order)."""
    path, digest, names, sums = Path(path), hashlib.sha256(), [], []
    count = letters = 0
    for some in records(path, digest, check):
        count += len(some.names)
        letters += sum(some.lengths)
        names += some.names
        while len(names) >= GROUP:
            sums.append(_sum(names[:GROUP]))
            del names[:GROUP]
    if names:
        sums.append(_sum(names))
    return {"records": count, "letters": letters, "names": sums, "sha256": digest.hexdigest(), "size_bytes": path.stat().st_size}


def _short(names: list[bytes]) -> bytes:
    return _REST.sub(b"", b"\n".join(names))


def _sum(names: list[bytes]) -> str:
    return hashlib.sha256(_short(names)).hexdigest()


def unlike(first: str | Path, second: str | Path, check: Callable[[], None] = lambda: None) -> tuple[int, str, str] | None:
    """The first pair whose names differ: its number and the two names."""
    def names(path) -> Iterator[bytes]:
        for some in records(Path(path), check=check):
            yield from _short(some.names).split(b"\n")
    for number, (one, two) in enumerate(zip(names(first), names(second)), 1):
        if one != two:
            return number, *(name[1:61].decode("utf-8", "replace") for name in (one, two))
    return None


def helper(context) -> Callable:
    """What a helper process does: helper(context)("tally", path, check)."""
    return work


def work(task: str, *arguments):
    return {"look": look, "tally": tally, "unlike": unlike}[task](*arguments)
