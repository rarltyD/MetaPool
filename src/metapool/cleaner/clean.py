"""Remove host reads from one sample with Bowtie2 (MetaCleaner).

Bowtie2 reads the sample from its standard input in its tab-separated format
(--tab5, one read per line) under ordinal names r1, r2, … (mates: r1a and r1b),
so its SAM output (--reorder: input order at any thread count) is matched to the
input record by record. A record — a pair: both mates — is kept only if none of
its reads aligned (the strict pair rule of Hostile and KneadData; never Bowtie2's
--un-conc). Mates are aligned as single reads: Bowtie2's paired mode missed 27 of
100 pairs with one host mate in a check, and its mate rescue cannot remove more under this rule (a rescued mate's partner
has aligned already). Kept records are written with their exact input bytes, so a cleaned
file is a subsequence of its input. A FASTA read has no qualities: it gets
«I» (Phred 40), which is what Bowtie2 -f assumes. A read shorter than MIN_LETTERS
(30; an empty one too) is sent as «N»: Bowtie2 filters it and reports it unaligned,
so it is never removed on its own (see MIN_LETTERS).

Any mismatch between the SAM stream and the input (a name out of order, a missing
or extra line, Bowtie2 failing) stops the sample: nothing is published.
"""

from __future__ import annotations

from contextlib import suppress
import gzip
import hashlib
from pathlib import Path
import shutil
import subprocess
import threading
from typing import Callable, Iterator

from metapool.cleaner.reads import RawRecord, raw_records
from metapool.runtime.input import names_differ

SETTINGS = ("--end-to-end", "--sensitive", "-k", "1", "--reorder", "--seed", "0", "--no-hd")
PAIR_RULE = "a pair is removed if either mate aligns to the host"


class CleaningError(RuntimeError):
    pass


def bowtie2_argv(program: str | Path, index: str | Path, threads: int, paired: bool = False) -> list[str]:
    """Pairs go as single reads too (see above). SAM goes to stdout: "-S -" would be a file named "-"."""
    return [str(program), *SETTINGS, "-p", str(threads), "-x", str(index), "--tab5", "-"]


# A read shorter than this is never removed on its own: on a bee genome (225 Mbp) a random
# 20-letter read aligns end-to-end by chance ~0.7 times, a 30-letter one ~4e-5 times
# (a 2-letter test read «aligned»). Kaiju MEM needs 33
# letters (11 amino acids) anyway. Such a read is sent as «N»: Bowtie2 filters it and
# reports it unaligned. A pair still goes if its other mate aligns.
MIN_LETTERS = 30


def _tab(sequence: str, quality: str | None) -> str:
    if len(sequence) < MIN_LETTERS:
        return "N\tI"
    return f"{sequence}\t{quality if quality is not None else 'I' * len(sequence)}"


def _mate_name(record: RawRecord) -> bytes:
    """A read's name as the mates are compared by: what stands before the first space, tab or / of its first line."""
    header = record.raw.split(b"\n", 1)[0].rstrip(b"\r")[1:]
    end = len(header)
    for divides in (b" ", b"/", b"\t", b"\r"):
        place = header.find(divides)
        if place >= 0:
            end = min(end, place)
    return header[:end]


def _feed(stream, first: Path, second: Path | None, problem: list) -> None:
    reading = [raw_records(path) for path in (first, second) if path is not None]
    try:
        records = zip(*reading) if second is not None else ((record, None) for record in reading[0])
        for index, (one, two) in enumerate(records, 1):
            if two is None:
                line = f"r{index}\t{_tab(one.sequence, one.quality)}\n"
            else:
                # Mates go together by their place in the two files, here and in Bowtie2 itself. Files ordered
                # otherwise would make pairs of reads that are not mates, and the host of one would take the other
                # away without a word, so the names are looked at while they are read.
                if _mate_name(one) != _mate_name(two):
                    raise CleaningError(names_differ(_mate_name(one).decode("utf-8", "replace"),
                                                     _mate_name(two).decode("utf-8", "replace"), index))
                line = f"r{index}a\t{_tab(one.sequence, one.quality)}\nr{index}b\t{_tab(two.sequence, two.quality)}\n"
            stream.write(line.encode("utf-8"))
    except BrokenPipeError:
        pass
    except BaseException as error:  # reported by the reader: Bowtie2 then sees a short input
        problem.append(error)
    finally:
        for reader in reading:      # the error is kept, and with it this frame: the files would stay open
            with suppress(Exception):
                reader.close()
        try:
            stream.close()
        except OSError:
            pass


def _paired(first: Path, second: Path | None) -> Iterator[tuple[RawRecord, RawRecord | None]]:
    if second is None:
        for record in raw_records(first):
            yield record, None
        return
    ones, twos = raw_records(first), raw_records(second)
    for one in ones:
        two = next(twos, None)
        if two is None:
            raise CleaningError(f"{second.name} has fewer reads than {first.name}")
        yield one, two
    if next(twos, None) is not None:
        raise CleaningError(f"{second.name} has more reads than {first.name}")


def _sam_records(lines, paired: bool) -> Iterator[tuple[str, bool]]:
    """(name, aligned) per input record; a pair (r<N>a, r<N>b) is aligned if either mate is."""
    pending = None
    for raw in lines:
        if raw.startswith(b"@"):
            continue
        fields = raw.split(b"\t", 2)
        if len(fields) < 3:
            raise CleaningError("Bowtie2 wrote an incomplete SAM line")
        flag = int(fields[1])
        if flag & 0x9C1:  # paired, secondary or supplementary: one unpaired line per read is expected
            raise CleaningError(f"Bowtie2 wrote an unexpected SAM line (flag {flag})")
        qname, aligned = fields[0].decode("ascii"), not flag & 0x4
        if not paired:
            yield qname, aligned
        elif pending is None:
            if not qname.endswith("a"):
                raise CleaningError(f"SAM mates out of order: {qname} where a first mate was expected")
            pending = (qname[:-1], aligned)
        else:
            if qname != pending[0] + "b":
                raise CleaningError(f"SAM mates out of order: {pending[0]}a then {qname}")
            yield pending[0], pending[1] or aligned
            pending = None
    if pending is not None:
        raise CleaningError("Bowtie2 output ends inside a pair")


class _GzipOut:
    """A new gzip file (no name, no time inside: the same reads give the same bytes); close() closes both."""

    def __init__(self, path: Path):
        self.raw = path.open("xb")
        self.gzip = gzip.GzipFile(filename="", mode="wb", fileobj=self.raw, mtime=0, compresslevel=4)
        self.write = self.gzip.write

    def close(self) -> None:
        try:
            self.gzip.close()
        finally:
            self.raw.close()


def _open_out(path: Path) -> _GzipOut:
    return _GzipOut(path)


def clean_sample(aligner_argv: list[str], first: Path, second: Path | None, out_first: Path,
                 out_second: Path | None, *, host_first: Path | None = None, host_second: Path | None = None,
                 stderr_path: Path, check_cancelled: Callable[[], None] | None = None) -> dict:
    """Run the aligner over one sample; write the kept records (gzip) and return the counts.

    aligner_argv reads tab5/tab6 from stdin and writes SAM to stdout (bowtie2_argv).
    The outputs must not exist yet; on any error they are removed."""
    paired = second is not None
    if paired != (out_second is not None):
        raise ValueError("A pair needs two outputs, single reads one")
    outputs = [path for path in (out_first, out_second, host_first, host_second) if path is not None]
    check = check_cancelled or (lambda: None)
    problem: list = []
    with stderr_path.open("wb") as errors:
        process = subprocess.Popen(aligner_argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                                   bufsize=1 << 20)
        feeder = threading.Thread(target=_feed, args=(process.stdin, first, second, problem), daemon=True)
        feeder.start()
        streams = []
        counts = {"records": 0, "removed": 0, "kept": 0, "too_short_to_judge": 0}
        try:
            streams = [_open_out(path) for path in outputs]
            out1, out2 = streams[0], streams[1] if paired else None
            host1 = streams[2 if paired else 1] if host_first is not None else None
            host2 = streams[3] if paired and host_second is not None else None
            sam = _sam_records(process.stdout, paired)
            for index, (one, two) in enumerate(_paired(first, second), 1):
                if index % 4096 == 0:
                    check()
                found = next(sam, None)
                if found is None:
                    code = process.wait()
                    reason = (f"exit code {code}: " + stderr_path.read_text(encoding="utf-8", errors="replace")[-400:]
                              if code else str(problem[0]) if problem else "its output ended early")
                    raise CleaningError(f"Bowtie2 stopped after {index - 1} reads ({reason})")
                name, aligned = found
                if name != f"r{index}":
                    raise CleaningError(f"SAM out of input order: read {index} came back as {name}")
                counts["records"] += 1
                if len(one.sequence) < MIN_LETTERS and (two is None or len(two.sequence) < MIN_LETTERS):
                    counts["too_short_to_judge"] += 1  # kept: no read of it could be judged
                if aligned:
                    counts["removed"] += 1
                    if host1 is not None:
                        host1.write(one.raw)
                        if host2 is not None:
                            host2.write(two.raw)
                else:
                    counts["kept"] += 1
                    out1.write(one.raw)
                    if out2 is not None:
                        out2.write(two.raw)
            if next(sam, None) is not None:
                raise CleaningError("Bowtie2 reported more reads than the input has")
            if process.wait() != 0:
                raise CleaningError(f"Bowtie2 failed with exit code {process.returncode}: "
                                    + stderr_path.read_text(encoding="utf-8", errors="replace")[-400:])
            feeder.join()
            if problem:
                raise problem[0]
            for stream in streams:
                stream.close()
            streams = []
        except BaseException:
            if process.poll() is None:
                process.kill()
            process.wait()
            for stream in streams:
                try:
                    stream.close()
                except OSError:
                    pass
            for path in outputs:
                path.unlink(missing_ok=True)
            raise
        finally:
            process.stdout.close()
    if counts["kept"] + counts["removed"] != counts["records"]:
        raise CleaningError("Counts do not balance")
    counts["paired"] = paired
    counts["pair_rule"] = PAIR_RULE if paired else "a read is removed if it aligns to the host"
    counts["short_read_rule"] = f"a read shorter than {MIN_LETTERS} letters is never removed on its own"
    counts["bowtie2_summary"] = stderr_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-8:]
    return counts


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def gunzip_bytes(path: Path) -> bytes:
    with gzip.open(path, "rb") as stream:
        return stream.read()


def which(program: str) -> str | None:
    return shutil.which(program)
