"""Adapters and poor ends cut off the reads of one sample with fastp, and every read accounted for.

The user's files are only read. fastp runs as a program of its own, on two threads or more: on one it does not notice a full
disk, and its archives are other bytes than on several (where they do not depend on the number). Beside it each file is read by
our own rules (reads.py): what fastp says to have read must be what is in the files, what it says to have written what is in
the new ones, and the two new files of a pair must hold the same reads in the same order. Else the sample has failed.

Which adapters: fastp would guess an unknown one from the letters that repeat, and takes a piece of a small genome that fills a
sample (a phage) for it. So the first reads are asked for the beginnings of the known adapters, as Trim Galore does; what is
not known is still cut off pairs, by the overlap of their two reads, which needs no letters of an adapter.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
import gzip
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile

from metapool.cleaner.provenance import find_cleaning
from metapool.platform.process import ProcessCancelled, ProcessRunner
from metapool.trim.reads import GZIP, TrimError

LONGEST = 1000          # letters of a read: longer ones are of other sequencers, and other programs cut them
WINDOW = 4              # letters whose mean quality decides where a tail is cut
MARK = 13               # letters by which an adapter is looked for
ENOUGH = 10             # reads that hold it, of those looked at: fewer are chance
POLY_G = 5000           # one read of so many that ends in ten G: the sequencer writes G where it sees nothing
MOST_THREADS = 16       # fastp takes no more


@dataclass(frozen=True)
class Kind:
    """The adapters of a kind of library: what follows a short fragment in the first and in the second read."""
    name: str
    first: str
    second: str


KINDS = {"truseq": Kind("Illumina TruSeq", "AGATCGGAAGAGCACACGTCTGAACTCCAGTCA", "AGATCGGAAGAGCGTCGTGTAGGGAAAGAGTGT"),
         "nextera": Kind("Illumina Nextera", "CTGTCTCTTATACACATCT", "CTGTCTCTTATACACATCT"),
         "mgi": Kind("MGI, BGI", "AAGTCGGAGGCCAAGCGGTCTTAGGAAGACAA", "AAGTCGGATCGTAGCCATGTCGTTCTGTGAGCCAAGGAGTTG")}


@dataclass(frozen=True)
class Settings:
    adapters: str = "auto"      # auto, none, one of KINDS, or letters: one sequence, or those of R1 and R2 with a comma between
    tail_quality: int = 20      # 0: tails are left as they are
    shortest: int = 33          # Kaiju finds nothing in fewer than 11 amino acids
    poly_g: str = "auto"        # auto, yes, no

    def __post_init__(self):
        if self.adapters not in {"auto", "none", *KINDS} and not re.fullmatch(r"[ACGT]{6,200}(,[ACGT]{6,200})?", self.adapters):
            raise TrimError("An adapter is written with the letters A, C, G and T, six of them or more: {letters}", letters=self.adapters)
        if not 0 <= self.tail_quality <= 30:            # fastp takes no more, whatever its help says
            raise TrimError("The quality of the tails is from 1 to 30; 0 leaves them as they are")
        if not 1 <= self.shortest <= LONGEST:
            raise TrimError("The shortest read is from 1 to {most} letters", most=LONGEST)
        if self.poly_g not in {"auto", "yes", "no"}:
            raise TrimError("Runs of G: auto, yes or no")


@dataclass(frozen=True)
class Sample:
    label: str
    name: str                   # how its new files begin
    first: Path
    second: Path | None

    @property
    def files(self) -> list[Path]:
        return [self.first] if self.second is None else [self.first, self.second]

    @property
    def outputs(self) -> list[str]:
        return [f"{self.name}.trimmed.fq.gz"] if self.second is None else [f"{self.name}_{mate}.trimmed.fq.gz" for mate in ("R1", "R2")]


def marks() -> tuple[bytes, ...]:
    """What the first reads are asked for: of every kind the beginning in R1, then in R2."""
    return tuple(letters[:MARK].encode() for kind in KINDS.values() for letters in (kind.first, kind.second))


def checked(sample: Sample, seen: list[dict]) -> None:
    """Refuses what fastp would take without a word and MetaPool should not."""
    for path, one in zip(sample.files, seen):
        if one["longest"] > LONGEST:
            raise TrimError("{file} has reads of {longest} letters. Trimming is for the short reads of Illumina and MGI, up to {most}",
                            file=path.name, longest=one["longest"], most=LONGEST)
        # The sign of a quality is 33 more than its number; before 2011 it was 64 more. «K» is 42, more than those sequencers gave.
        if one["lowest"] >= 59 and one["highest"] > 75:
            raise TrimError("{file}: the qualities of its reads are in the encoding of sequencers before 2011 (Phred+64), which is not "
                            "read here", file=path.name)


def decided(settings: Settings, seen: list[dict]) -> dict:
    """The adapters and the runs of G: as they were asked for, else by what the first reads hold."""
    looked, runs = sum(one["reads"] for one in seen), sum(one["poly_g"] for one in seen)
    # of R1 and R2 each its own mark; where a kind begins alike in both, the two counts are one
    found = {key: sum(one["marks"][2 * place + mate] for mate, one in enumerate(seen)) for place, key in enumerate(KINDS)}
    kind = settings.adapters
    if kind == "auto":
        most = max(found, key=found.get)
        kind = most if found[most] >= ENOUGH else ""
    return {"looked_at": looked, "found": found, "runs_of_g": runs, "adapters": kind,
            "poly_g": settings.poly_g == "yes" or settings.poly_g == "auto" and runs * POLY_G >= looked}


def arguments(settings: Settings, choice: dict, paired: bool) -> list[str]:
    """What fastp is told beside its files."""
    kind = choice["adapters"]
    letters = [KINDS[kind].first, KINDS[kind].second] if kind in KINDS else kind.split(",") if kind not in ("", "none") else []
    if letters:
        adapters = ["--adapter_sequence", letters[0], *(["--adapter_sequence_r2", letters[-1]] if paired else [])]
    else:       # single reads: without this fastp guesses
        adapters = ["--disable_adapter_trimming"] if kind == "none" or not paired else []
    tail = ["--cut_tail", "--cut_tail_window_size", str(WINDOW), "--cut_tail_mean_quality", str(settings.tail_quality)] if settings.tail_quality else []
    return [*adapters, "--trim_poly_g" if choice["poly_g"] else "--disable_trim_poly_g", *tail,
            "--qualified_quality_phred", "15", "--unqualified_percent_limit", "40", "--n_base_limit", "5",
            "--length_required", str(settings.shortest), "--dont_eval_duplication"]


def packed(path: Path) -> bool:
    with path.open("rb") as stream:
        return stream.read(2) == GZIP


def trim_sample(runner: ProcessRunner, program: Path, pool, sample: Sample, seen: list[dict], folder: Path, settings: Settings,
                threads: int) -> dict:
    """Trims one sample into `folder`; returns what the record says of it. `pool`: runtime/helpers.py with the tasks of reads.py."""
    choice = decided(settings, seen)
    ends, paired, files = ["R1", "R2"], sample.second is not None, [path.resolve() for path in sample.files]
    # fastp tells an archive by the name of its file, so it is given names that are true; every sample its own, for the commands of all run by hand in one folder
    links = {f"in_{sample.name}_{end}.fastq" + (".gz" if packed(path) else ""): path for end, path in zip(ends, files)}
    given = [value for option, name in zip(("--in1", "--in2"), links) for value in (option, name)]
    written = [value for option, name in zip(("--out1", "--out2"), sample.outputs) for value in (option, name)]
    own = f"{sample.name}.fastp.json"
    argv = [*given, *written, *arguments(settings, choice, paired), "--thread", str(max(2, min(threads, MOST_THREADS))), "--json", own]
    with tempfile.TemporaryDirectory(prefix="metapool-trim-") as beside, ThreadPoolExecutor(1) as side:
        beside = Path(beside)
        for name, path in links.items():
            (beside / name).symlink_to(path)
        said = beside / "said"
        # the page fastp draws asks the Internet for its script: it is not kept
        whole = [str(program), *(str(beside / one) if one in links else one for one in argv), "--html", str(beside / "page.html")]

        def run() -> dict:
            runner.run(whole, cwd=folder, stdout=beside / "out", stderr=said)
            return {"seconds": round(runner.last_elapsed_seconds, 1), "peak_mb": round(runner.last_peak_rss_mb or 0)}
        running = side.submit(run)
        try:
            read = [pool.submit("tally", str(path)) for path in files]
            pool.wait()
        except BaseException:           # a file that is not whole says more than what fastp makes of it
            while not running.done():   # again and again: it may only be about to start
                runner.stop_running()
                wait([running], 0.2)
            raise
        try:
            took = running.result()
        except ProcessCancelled:
            raise
        except subprocess.CalledProcessError as error:
            words = [line for line in said.read_text("utf-8", "replace").splitlines() if "error" in line.lower()]
            if any("No space left" in line for line in words):
                raise TrimError("{sample}: the disk of the new folder is full", sample=sample.label) from None
            raise TrimError("{sample}: fastp has failed: {said}", sample=sample.label, said=" ".join(words)[-400:] or f"exit code {error.returncode}") from None
    before = [future.result() for future in read]
    _mates(pool, sample, sample.files, before)
    _whole(folder, sample.outputs)
    read = [pool.submit("tally", str(folder / name)) for name in sample.outputs]
    pool.wait()
    after = [future.result() for future in read]
    try:
        told = json.loads((folder / own).read_text(encoding="utf-8"))
    except ValueError:          # its record it writes without a look at whether there was room
        raise TrimError("{sample}: the disk of the new folder is full", sample=sample.label) from None
    facts = _accounted(sample, told, before, after)
    digests = {path: one["sha256"] for path, one in zip(sample.files, before)}
    return {"label": sample.label, "paired": paired,
            "inputs": [{"path": str(path), **_file(one)} for path, one in zip(sample.files, before)],
            "cleaning": find_cleaning(sample.first, sample.second, digests.__getitem__),
            "outputs": [{"file": name, **_file(one)} for name, one in zip(sample.outputs, after)], "fastp_json": own,
            **facts, "looked_at": choice["looked_at"], "found": choice["found"], "runs_of_g": choice["runs_of_g"],
            "adapters": choice["adapters"], "poly_g": choice["poly_g"], "links": {name: str(path) for name, path in links.items()},
            "command": shlex.join(["fastp", *argv]), **took}


def _file(one: dict) -> dict:
    return {key: one[key] for key in ("sha256", "size_bytes", "records", "letters")}


def _whole(folder: Path, names: list[str]) -> None:
    """Of a sample with no read left fastp makes a file of no bytes: it becomes an archive with nothing in it. What was written is on the disk then."""
    for name in names:
        with (folder / name).open("r+b") as stream:
            if not os.fstat(stream.fileno()).st_size:
                stream.write(gzip.compress(b"", mtime=0))
            stream.flush()
            os.fsync(stream.fileno())


def _mates(pool, sample: Sample, files: list[Path], found: list[dict]) -> None:
    """The two files of a pair hold the same reads in the same order."""
    if len(found) == 1:
        return
    first, second = found
    if first["records"] != second["records"]:
        raise TrimError("{sample}: its two files hold different numbers of reads, {first} and {second}: they are not the two files of "
                        "one pair, or one of them is cut short", sample=sample.label, first=first["records"], second=second["records"])
    if first["names"] != second["names"]:
        asked = pool.submit("unlike", *map(str, files))
        pool.wait()
        number, one, two = asked.result() or (0, "", "")
        raise TrimError("{sample}: the names of its two files differ at pair {number}: {first} and {second} (a name ends at its first "
                        "space, tab or /)", sample=sample.label, number=number, first=one, second=two)


def _accounted(sample: Sample, said: dict, before: list[dict], after: list[dict]) -> dict:
    """fastp's own numbers against those of the files: every read is kept, or left out for one reason."""
    mates, summary, why = len(before), said["summary"], dict(said["filtering_result"])
    records, kept = before[0]["records"], after[0]["records"]
    passed = why.pop("passed_filter_reads")
    left = {reason.removesuffix("_reads"): count // mates for reason, count in why.items()}
    told = [(said[f"read{mate}_{when}_filtering"][what], one[ours]) for when, files in (("before", before), ("after", after))
            for mate, one in enumerate(files, 1) for what, ours in (("total_reads", "records"), ("total_bases", "letters"))] + [(passed, kept * mates)]
    if any(theirs != ours for theirs, ours in told) or sum(left.values()) != records - kept or any(count % mates for count in why.values()):
        raise TrimError("{sample}: the numbers of fastp are not those of the files: {numbers}", sample=sample.label,
                        numbers=", ".join(f"{theirs}/{ours}" for theirs, ours in told) + f"; {records} - {kept}: {why}")
    if len(after) == 2 and after[0]["names"] != after[1]["names"]:
        raise TrimError("{sample}: the two new files do not hold the same reads in the same order", sample=sample.label)
    cut = said.get("adapter_cutting", {})

    def good(when: str) -> float:
        letters = summary[when]["total_bases"]
        return round(summary[when]["q30_bases"] / letters, 6) if letters else 0.0
    return {"records": records, "kept": kept, "left_out": left, "letters_before": sum(one["letters"] for one in before),
            "letters_after": sum(one["letters"] for one in after), "adapter_reads": cut.get("adapter_trimmed_reads", 0),
            "adapter_letters": cut.get("adapter_trimmed_bases", 0), "q30_before": good("before_filtering"), "q30_after": good("after_filtering")}


def adapters_named(kind: str, paired: bool, say: Callable[..., str]) -> str:
    """What was cut off as an adapter, for people; `say` gives a text in their language."""
    if kind == "none":
        return say("not cut")
    if not kind:
        return say("by the overlap of pairs") if paired else say("none known found")
    return KINDS[kind].name if kind in KINDS else kind
