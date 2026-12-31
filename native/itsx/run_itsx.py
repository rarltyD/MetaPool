"""Cuts the ITS region out of amplicon reads with ITSx.

  run_itsx.py --region ITS1 --forward CTTGGTCATTTAGAGGAAGTAA --reverse GCTGCGTTCTTCATCGATGC --threads 8 reads.fa regions.fa

reads.fa: FASTA, the reads as they are between the primers, all in the direction of the forward one; ";size=7" in a header says how
many reads it stands for. regions.fa: the same headers in the same order with the letters of the region alone; a read whose region is
not found, or is shorter than --shortest, is left out. Stands in the package beside ITSx's script, its models and hmmsearch, and runs
on any Python 3.9 or later.

ITSx knows the ends of the 18S, 5.8S and 28S genes by profile models of 45 letters. What is done around it, and why:

- The primers are put back for the search. They stand in those genes, and what is left of a gene behind its primer is often too
  short to be found: 11 letters of the 18S behind ITS1, 30 of the 5.8S before ITS2. No letter of a primer comes into the answer.
- hmmsearch multiplies its P-values by the number of sequences in the file, so ITSx finds a sequence in a short file and loses it
  in a long one. Here it is told one number always (bin/itsx -Z), the one of a file as long as ITSx itself makes them.
- Equal sequences are looked at once, and only with the models of the two ends of the region that is asked for.
- Most of the different sequences of a sequencer's run are one or two reads with an error, and ITSx would spend nearly all of its time
  on them. It is asked for those with --frequent reads or more. A rarer one whose pieces of the two genes are those of such a one, but
  for WRONG letters and none of these next to the region, is cut where the genes end there; for every other one ITSx is asked too.
  ITSx itself looks at nothing but these pieces, which hardly differ from fungus to fungus.
- ITSx keeps in memory everything that hmmsearch says, about 25 KB for a sequence, so it gets parts of 2,000 sequences, as many
  parts at a time as there are threads. The first parts are shorter: of few sequences every thread gets some.
- ITSx does not look whether what it writes arrives on the disk: on a full one it would find less and say nothing. So the free room
  is looked at before and after every run, and every region that its table says it writes must be in its file of sequences.
- Exit code 137: Linux ended ITSx or its hmmsearch, most likely for want of memory.
"""

from __future__ import annotations

import argparse
from array import array
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from hashlib import blake2b
from operator import ne
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
NUMBER = 10_000     # of sequences, as hmmsearch is told
PART = 2_000        # sequences that one run of ITSx gets
FIRST_PART = 250    # and one of the first runs, as many as there are threads; then twice as many, and so on
ROOM = 32 << 10     # bytes of the disk for a sequence while ITSx is at work: 6,500 (ITS1) to 25,000 (the whole ITS) were measured
KILLED = 137        # what a shell says of a program that was ended by SIGKILL
SHORTEST = 32       # VSEARCH leaves out shorter sequences without a word; here they are left out and counted
FREQUENT = 8        # reads from which ITSx itself is asked for a sequence: so many are needed for a sequence to be taken for real
WRONG, EDGE = 2, 6  # letters in which a rarer one's piece of a gene may be another, and those next to the region, which may not
KNOWN, PIECE = 1000, 10     # pieces of a gene that are compared, the most frequent; one of fewer letters says too little
# region: (the models of its two ends, the name of ITSx's file with it)
REGIONS = {"ITS1": (("1_SSU", "2_5.8"), "ITS1"), "ITS2": (("3_End", "4_LSU"), "ITS2"), "ITS": (("1_SSU", "2_5.8", "3_End", "4_LSU"), "full")}
COMPLEMENT = str.maketrans("ACGTRYSWKMBDHVN", "TGCAYRSWMKVHDBN")


class Failed(RuntimeError):
    pass


class Killed(Failed):
    pass


def records(path: Path) -> Iterator[tuple[str, str]]:
    """(header, letters) of a FASTA."""
    header, letters = None, []
    with path.open(encoding="ascii") as source:
        for line in source:
            if line[0] == ">":
                if header is not None:
                    yield header, "".join(letters)
                header, letters = line[1:].rstrip("\n"), []
            elif header is None:
                raise Failed(f"{path.name} is not a FASTA file: it does not begin with >")
            else:
                letters.append(line.strip())
    if header is not None:
        yield header, "".join(letters)


def write_models(source: Path, target: Path, ends: tuple[str, ...]) -> int:
    """The models of these ends alone, in ITSx's order; how many they are."""
    count = 0
    *models, rest = source.read_text(encoding="ascii").split("//\n")
    if rest:
        raise Failed(f"The models of ITSx are cut short: {source}")
    with target.open("x", encoding="ascii", newline="\n") as out:
        for model in models:
            if re.search(r"^NAME +(\S+)", model, re.M)[1].startswith(ends):
                out.write(model + "//\n")
                count += 1
    return count


def places(text: str, region: str) -> dict[str, tuple[int, int]]:
    """{name: (first letter, last letter)} in ITSx's table of positions, counted from 1, of every sequence whose region it writes out: the
    ITS1 when the 18S before it was found and at least the beginning of the 5.8S behind it, the ITS2 likewise, the whole ITS when both
    genes around it were found in their order. The table also has places that are no region: up to the end of the sequence, for one."""
    found = {}
    for line in text.splitlines():
        name, _, *cells = line.split("\t")
        said = dict(cell.partition(": ")[::2] for cell in cells[:5])
        spans = {part: tuple(map(int, where.split("-"))) for part, where in said.items() if re.fullmatch(r"\d+-\d+", where)}
        if region == "ITS":
            if "SSU" in spans and "LSU" in spans and "Chimeric!" not in line:
                found[name] = spans["SSU"][1] + 1, spans["LSU"][0] - 1
        else:
            gene, unknown = ("SSU", "No start") if region == "ITS1" else ("LSU", "No end")
            first, last = spans.get(region, (0, 0))
            if gene in spans and said["5.8S"] not in ("Not found", unknown) and first < last:
                found[name] = first, last
    return found


def room_for(folder: Path, sequences: int) -> None:
    disk = os.statvfs(folder)
    free = disk.f_bavail * disk.f_frsize
    if free < ROOM * sequences:
        raise Failed(f"{free >> 20} MB are free on the disk, and ITSx may need {(ROOM * sequences >> 20) + 1} MB for {sequences} sequences")


def ask(folder: Path, models: Path, sequences: list[str], region: str) -> list[tuple[int, int] | None]:
    """Where the region is in each of these sequences: from which letter to which (counted from 0, the end not in it)."""
    folder.mkdir()
    (folder / "in.fa").write_text("".join(f">q{number}\n{letters}\n" for number, letters in enumerate(sequences)), encoding="ascii")
    os.symlink(models, folder / "models")       # ITSx does not quote the path of its models: this one has no blank
    done = subprocess.run([str(HERE / "bin/itsx"), "-Z", str(NUMBER), "-i", "in.fa", "-o", "x", "-p", "models", "-t", "F", "--cpu", "1",
                           "--preserve", "T", "--graphical", "F", "--complement", "F", "--heuristics", "T", "--only_full", "T",
                           "--save_regions", "all"], cwd=folder, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace")
    if done.returncode == KILLED or done.returncode and "hmmsearch was killed" in done.stderr:
        raise Killed("Linux ended ITSx or its hmmsearch")
    if done.returncode:
        raise Failed(f"ITSx failed (exit code {done.returncode}): {(done.stderr or done.stdout).strip()[-600:]}")
    room_for(folder, len(sequences))
    counted = re.search(r"^Number of sequences in input file:\s+(\d+)", (folder / "x.summary.txt").read_text(encoding="ascii"), re.M)
    if counted is None or int(counted[1]) != len(sequences):
        raise Failed(f"ITSx read {counted[1] if counted else 'none'} of {len(sequences)} sequences")
    where = places((folder / "x.positions.txt").read_text(encoding="ascii"), region)
    # The file with the whole ITS has one letter of the 28S more than ITSx's own table and its file of ITS2 have: the table is taken.
    more = 1 if region == "ITS" else 0
    found: list[tuple[int, int] | None] = [None] * len(sequences)
    for header, letters in records(folder / f"x.{REGIONS[region][1]}.fasta"):
        start, end = where.pop(header, (0, 0))      # none for one that is not in the table, or comes a second time
        if not start or len(letters) != end + more - start + 1 or sequences[int(header[1:])][start - 1:end + more] != letters.upper():
            raise Failed(f"ITSx's table and its sequences do not agree: {header} of {folder.name}")
        found[int(header[1:])] = start - 1, end
    if where:
        raise Failed(f"ITSx did not write out every region of its table: {next(iter(where))} of {folder.name} is missing")
    shutil.rmtree(folder)
    return found


class Gene:
    """What the sequences ITSx has answered for have of the gene on one side of the region, from the primer to the region."""

    def __init__(self, found: Counter):
        """`found`: {the letters of such a piece: how many reads have it}"""
        self.known = [text for text in sorted(found, key=lambda text: (-found[text], text)) if len(text) >= PIECE][:KNOWN]
        self.alike: dict[int, dict[str, int]] = {}
        for place, text in enumerate(self.known):
            self.alike.setdefault(len(text), {})[text] = place

    def length(self, letters: str) -> int | None:
        """How many of the first letters are of the gene; nothing when they are like none of the known pieces."""
        same = [texts[letters[:size]] for size, texts in self.alike.items() if letters[:size] in texts]
        if same:
            return len(self.known[min(same)])
        best, length = WRONG + 1, None
        for text in self.known:
            size = len(text)
            if letters[size - EDGE:size] == text[-EDGE:]:
                wrong = sum(map(ne, text, letters))
                if wrong < best:
                    best, length = wrong, size
        return length


def reads_of(header: str) -> int:
    size = re.search(r";size=(\d+)", header)
    return int(size[1]) if size else 1


def state(path: Path) -> tuple[int, int, int]:
    about = path.stat()
    return about.st_ino, about.st_size, about.st_mtime_ns


def cut(source: Path, target: Path, region: str, forward: str, reverse: str, *, shortest: int = SHORTEST, threads: int = 1, part: int = PART,
        frequent: int = FREQUENT, said=lambda text: None) -> dict[str, int]:
    """Writes the regions; returns how many sequences there were, how many different ones, for how many of these ITSx was asked, in how many
    sequences the region was found and in how many of these it was too short."""
    if target.exists():
        raise Failed(f"{target} is there already")
    before, after, was = forward, reverse.translate(COMPLEMENT)[::-1], state(source)
    seen: dict[bytes, int] = {}         # what is known of a sequence by its letters: its number among the different ones
    which, reads = array("L"), array("Q")   # for every sequence of the file, that number; for every different one, its reads
    for header, letters in records(source):
        place = seen.setdefault(blake2b(letters.upper().encode("ascii"), digest_size=16).digest(), len(reads))
        if place == len(reads):
            reads.append(0)
        reads[place] += reads_of(header)
        which.append(place)
    seen.clear()
    starts, ends = array("l", [-1]) * len(reads), array("l", [-1]) * len(reads)     # where the region is, -1 when it is not found
    counts = {"sequences": 0, "different": len(reads), "asked": 0, "found": 0, "short": 0}
    pieces, begun = (Counter(), Counter()), 0   # of the gene before the region, and of the one behind it, this from its end

    def different() -> Iterator[tuple[int, str]]:
        """Every different sequence, in the order of the file; they were numbered in it."""
        new = 0
        for place, (_, letters) in zip(which, records(source)):
            if place == new:
                new += 1
                yield place, letters.upper()

    with tempfile.TemporaryDirectory(prefix=".itsx-", dir=target.resolve().parent) as work, ThreadPoolExecutor(threads) as pool:
        models = Path(work) / "models"
        models.mkdir()
        if not write_models(HERE / "itsx/models/F.hmm", models / "F.hmm", REGIONS[region][0]):
            raise Failed("The package has no models of this region")
        running: dict = {}

        def take(all_of_them: bool) -> None:
            """The answers that are ready; waits while more parts run than there are threads."""
            while running and (all_of_them or len(running) > threads):
                for job in wait(running, return_when=FIRST_COMPLETED).done:
                    share, asked = running.pop(job)
                    for (place, letters), one in zip(asked, job.result()):
                        if one is not None:     # what was put back is not the read's own
                            start = max(0, one[0] - len(before))
                            end = max(start, min(one[1] - len(before), len(letters)))
                            starts[place], ends[place] = start, end
                            if reads[place] >= frequent and start < end:
                                pieces[0][letters[:start]] += reads[place]
                                pieces[1][letters[end:][::-1]] += reads[place]
                    said(f"Finding {region} {share}%")

        def begin(asked: list[tuple[int, str]], share: int) -> None:
            nonlocal begun
            begun += 1
            counts["asked"] += len(asked)
            room_for(Path(work), len(asked) + sum(len(others) for _, others in running.values()))
            running[pool.submit(ask, Path(work) / f"part{begun}", models, [before + letters + after for _, letters in asked], region)] = share, asked
            take(False)
        try:
            for rare in (False, True):
                genes, waiting = [Gene(found) for found in pieces], []
                for place, letters in different():
                    if (reads[place] < frequent) != rare:
                        continue
                    if rare and (start := genes[0].length(letters)) is not None and (behind := genes[1].length(letters[::-1])) is not None \
                            and start + behind < len(letters):
                        starts[place], ends[place] = start, len(letters) - behind
                        continue
                    waiting.append((place, letters))
                    if len(waiting) >= min(part, FIRST_PART << min(20, begun // threads)):
                        begin(waiting, 50 * rare + 50 * place // len(reads))
                        waiting = []
                if waiting:
                    begin(waiting, 50 * rare + 49)
                take(True)      # the rarer ones are compared with all the others, whichever of these were ready first
        except BaseException:
            for job in running:
                job.cancel()
            raise
    out = target.open("x", encoding="ascii", newline="\n")
    try:
        with out:
            for place, (header, letters) in zip(which, records(source)):
                counts["sequences"] += 1
                if starts[place] >= 0:
                    counts["found"] += 1
                    if ends[place] - starts[place] < shortest:
                        counts["short"] += 1
                    else:
                        out.write(f">{header}\n{letters[starts[place]:ends[place]].upper()}\n")
        if counts["sequences"] != len(which) or state(source) != was:       # it is read twice
            raise Failed(f"{source.name} was changed while it was read")
    except BaseException:
        target.unlink()     # a file with a part of the answers is taken for the whole
        raise
    return counts


def primer(text: str) -> str:
    letters = text.upper()
    if set(letters) - set("ACGTRYSWKMBDHVN"):
        raise ValueError
    return letters


def positive(text: str) -> int:
    if int(text) < 1:
        raise ValueError
    return int(text)


def main(argv=None) -> int:
    cli = argparse.ArgumentParser(prog="itsx", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--region", required=True, choices=REGIONS, help="ITS: from the end of the 18S to the beginning of the 28S")
    cli.add_argument("--forward", type=primer, default="", help="the forward primer, which was cut off the reads")
    cli.add_argument("--reverse", type=primer, default="", help="the reverse primer, as it is ordered")
    cli.add_argument("--shortest", type=positive, default=SHORTEST, help="a region of fewer letters is left out (usual: %(default)s)")
    cli.add_argument("--threads", type=positive, default=1, help="how many runs of ITSx at a time")
    cli.add_argument("--part", type=positive, default=PART, help="the most sequences for one run of ITSx; the answer does not depend on it (usual: %(default)s)")
    cli.add_argument("--frequent", type=positive, default=FREQUENT, help="ITSx is asked for every sequence with so many reads, and for those of the rarer "
                     "ones that have other pieces of the genes beside the region (usual: %(default)s; 1: for all)")
    cli.add_argument("reads", type=Path)
    cli.add_argument("regions", type=Path)
    args = cli.parse_args(argv)
    try:
        counts = cut(args.reads, args.regions, args.region, args.forward, args.reverse, shortest=args.shortest, threads=args.threads, part=args.part,
                     frequent=args.frequent, said=lambda text: print(text, end="\r", file=sys.stderr, flush=True))
    except (Failed, OSError) as error:
        print(f"itsx: {error}", file=sys.stderr)
        return KILLED if isinstance(error, Killed) else 1
    print("{sequences} sequences, {different} of them different, ITSx asked for {asked}; {region} found in {found}, in {short} of these shorter than "
          "{least} letters".format(region=args.region, least=args.shortest, **counts), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
