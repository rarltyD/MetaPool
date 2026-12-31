"""One analysis: what is looked at before it begins, the run, and the folder it leaves.

Nothing starts that cannot end well: the first reads of every sample say whether the primers are where they should be and
whether the two reads of a pair can meet; the memory and the disk are counted. The work is done in a folder of its own on
the Linux disk; the results appear in one piece under their name, or not at all.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
import gzip
from itertools import islice
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import statistics
import time
import uuid
import zlib

from metapool import __version__, display_version
from metapool.core.files import rename_new
from metapool.engines.kaiju.registry import sha256_file
from metapool.genus import NAME, diversity, primers, reference, report, route, samples as sample_table, tables
from metapool.genus.route import Sample, Settings
from metapool.genus.tools import Programs, charts_here, itsx_here
from metapool.genus.words import GenusError, Percent, Text, joined
from metapool.platform.disk import FLOOR, DiskGuard, gib, low_space_message, planning_room, room as disk_room
from metapool.results.kaiju_outputs import chart_middle, chart_sets
from metapool.runtime.store import JobError, exclusive_file

LOOKED, EVERY = 1000, 5   # reads looked at before an analysis: every fifth of the first ones, so many
ENOUGH = 0.5              # the share of them that must have the primers
FEW = 0.01                # and in a sample of a library that holds what several pairs of primers copied
MANY_LOST = 0.25          # such a share of the pairs that could not be merged is said
OTHERS_BEGIN = Text("The reads begin with other primers, {pair}: {samples}")
NO_PRIMERS = Text("The primers are not at the beginning of the reads. Check the pair of primers; if whoever made the reads has cut them off "
                  "already, say so in the settings: {samples}")
OTHERS_LEFT = Text("A part of the reads begins with other primers, {pair}; these are left out. Analyse them by themselves: {samples}")
REST_LEFT = Text("Fewer than half of the reads begin with these primers; the others are left out: {samples}")
KEPT = ("samples.fa", "unique.fa", "denoised.fa", "asv.fa", "chimeras.fa", "table.tsv", "taxonomy.tsv")  # their SHA-256 are kept
ITSX_MB = 120               # memory of one run of ITSx: 2,000 sequences and what hmmsearch says of them
UNFINISHED = ".unfinished-"  # in the name of the results until they are whole
STAGING = ".results"         # in the folder of the work: where they are
HELD = 60                    # seconds to wait for a program that holds a file of the finished results
README = """{title}
{line}

report.html        everything on one page, for a web browser (no internet needed)
krona.html         the names of every sample as a Krona chart
asv_table.tsv      the reads of every ASV in every sample, with its name
asv.fasta          the sequences of the ASVs
taxonomy.tsv       every ASV: its names with their support, its reads, whether it was kept
taxa/              the reads and the shares of every {ranks}
reads.tsv          the reads of every sample after each step
filters.tsv        how many reads left, and why
controls.tsv       what was found in the negative controls (if there were any)
alpha.tsv          how many kinds a sample has; rarefaction.tsv: how many at fewer reads
beta/              how far the samples are from each other, and the test of the groups
samples.tsv        the samples as they were given; the window and the command line read it again
run.json           settings, versions, the SHA-256 of the reads, the reference and the results
commands.sh        the commands of the programs, to do the same by hand

Shares are of reads, not of cells. An ASV is a sequence, not a species. Names count from the support
given in run.json. {species}
"""


def readme(settings: Settings, ranks: tuple[str, ...]) -> str:
    title = f"{NAME}: {settings.gene.readme}"
    return README.format(title=title, line="=" * len(title), ranks=", ".join(ranks), species=(
        "A species is named where the ASV is also near enough to a sequence of it; run.json\nsays how near." if settings.names_species else
        "A species, where the database has them, is only in taxonomy.tsv, as not confirmed."))


def kept(settings: Settings) -> tuple[str, ...]:
    """The files between the steps whose SHA-256 are in run.json."""
    return (*KEPT, "nearest.tsv") if settings.names_species else KEPT


@dataclass
class Job:
    name: str
    samples: list[Sample]
    settings: Settings
    reference: Path              # the package (reference.py)
    out: Path                    # the folder of results; the analysis gets one of its own in it
    work: Path                   # a folder on the Linux disk for the files between the steps
    threads: int = 4
    memory_mb: int | None = None
    language: str = "en"
    krona: bool = True


@dataclass
class Findings:
    """What was seen before the work: with a problem it does not begin."""
    problems: list[Text] = field(default_factory=list)
    warnings: list[Text] = field(default_factory=list)
    samples: list[dict] = field(default_factory=list)
    chart: bool = True           # the Krona chart can be drawn on this Linux


# --- before the work -----------------------------------------------------------------------------------------------

def some_reads(path: Path) -> list[str]:
    """The letters of some of the first reads of a FASTQ file; none, if it has no reads."""
    with path.open("rb") as raw:
        packed = raw.read(2) == b"\x1f\x8b"
        raw.seek(0)
        with gzip.GzipFile(fileobj=raw) if packed else raw as stream:
            head = [line.rstrip(b"\r\n") for line in islice(stream, 4 * LOOKED * EVERY)]
    if not head and path.suffix == ".gz" and not packed:
        raise EOFError  # an archive of nothing has some bytes too: this one was never copied
    if head and (len(head) < 4 or any(line[:1] != b"@" for line in head[::4]) or any(line[:1] != b"+" for line in head[2::4])):
        raise ValueError
    return [line.decode("ascii").upper() for line in head[1::4 * EVERY]]


def look_at(sample: Sample, settings: Settings, middle: int) -> tuple[dict, list[tuple[str, Text]]]:
    """What the first reads of a sample say: numbers for the window, and problems and warnings; {samples} is still to be
    filled, for many samples may have the same."""
    try:
        reads = [some_reads(path) for path in sample.files]
    except (OSError, EOFError, zlib.error):
        return {"label": sample.label}, [("problem", Text("A file cannot be read: it is damaged or was cut short. Copy it again: {samples}"))]
    except ValueError:
        return {"label": sample.label}, [("problem", Text("Cannot be read as FASTQ (reads with their qualities, .gz or not): {samples}"))]
    if sample.control and not any(reads):
        return {"label": sample.label}, [("warning", Text("Negative controls without a single read: {samples}"))]
    if not all(reads):
        return {"label": sample.label}, [("problem", Text("There is not a single read in a file. Copy it again, or leave the sample out: {samples}"))]
    pair, one = settings.pair, len(reads) == 1
    if one:
        reads.append([primers.reverse_complement(read) for read in reads[0]])
    seen = primers.look(list(zip(*reads)), pair, settings.primer_errors)
    lengths = [round(statistics.median(map(len, mates))) for mates in reads]
    other = max(seen["others"], key=seen["others"].get)
    begun, begin = primers.PAIRS[other], seen["found"] + (seen["turned"] if settings.both_directions else 0)
    others = f"{begun.names}, {begun.region}" + ("" if begun.gene == pair.gene else f" ({begun.gene})")
    found = {"label": sample.label, "primers": round(seen["found"], 3), "turned": round(seen["turned"], 3), "lengths": lengths[:len(sample.files)]}
    said = []
    if settings.primers_cut:
        if seen["found"] >= ENOUGH:
            return found, [("problem", Text("The primers are still on the reads, though the settings say they were cut off: {samples}"))]
    elif begin < ENOUGH <= seen["found"] + seen["turned"]:
        said.append(("problem", Text("A part of the reads runs the other way: the reverse primer comes first. Allow both directions in "
                                     "the settings: {samples}")))
    elif begin < primers.SOME and seen["others"][other] >= ENOUGH:
        said.append(("problem", Text(OTHERS_BEGIN.text, pair=others)))
    elif begin < ENOUGH and seen["late"] >= ENOUGH / 2:
        said.append(("problem", Text("There are letters before the primers (a barcode or a spacer). MetaGenus does not cut these off yet: "
                                     "{samples}")))
    elif begin < primers.SOME:
        said.append(("problem", NO_PRIMERS))
    else:       # a library may hold what several pairs of primers copied: this analysis is of one of them
        if seen["others"][other] >= primers.SOME:
            said.append(("warning", Text(OTHERS_LEFT.text, pair=others)))
        elif begin < ENOUGH:
            said.append(("warning", REST_LEFT))
        if seen["turned"] >= primers.SOME and not settings.both_directions:
            said.append(("warning", Text("A part of the reads runs the other way, the reverse primer first; these are left out: {samples}")))
    if not one:
        rest = [length - (0 if settings.primers_cut else len(letters)) for length, letters in zip(lengths, (pair.forward, pair.reverse))]
        rest = [min(length, wanted or length) for length, wanted in zip(rest, (settings.length_1, settings.length_2))]
        meet = sum(rest) - middle
        if meet < settings.overlap:
            said.append(("problem", Text("The two reads of a pair are too short to meet: they have {first} and {second} letters, and about "
                                         "{middle} lie between the primers: {samples}", first=rest[0], second=rest[1], middle=middle)))
        elif meet < 20:
            said.append(("warning", Text("The two reads of a pair meet in few letters, about {count}; many pairs may be lost: {samples}",
                                         count=meet)))
        elif pair.gene != "16S" and sum(rest) - settings.overlap < min(pair.rarely or pair.longest, pair.longest):  # long ones are no errors: whole orders have them
            said.append(("warning", Text("Pairs with more than {count} letters between the primers cannot be merged, so fungi with a longer ITS "
                                         "region are lost: {samples}", count=sum(rest) - settings.overlap) if pair.gene == "ITS" else
                         Text("Pairs with more than {count} letters between the primers cannot be merged, so eukaryotes in which this part "
                              "of the gene is longer are lost: {samples}", count=sum(rest) - settings.overlap)))
    if sample.control and any(kind == "problem" for kind, _ in said):  # the samples say whether the settings are right
        said = [("warning", Text("In these negative controls most reads do not begin with the primers or are too short to be merged. This is "
                                 "usual for controls: {samples}"))]
    return found, said


def ready(job: Job, manifest: dict, check: Callable[[], None]) -> Findings:
    """Everything that can be known before the work begins."""
    found, samples, settings = Findings(), job.samples, job.settings
    reference.of_this_gene(settings.pair, manifest["gene"])
    name = reference.used(manifest, settings.pair)
    entry = manifest["files"][name]
    middle = settings.pair.expected if name == reference.WHOLE else entry["length"]["middle"]
    if not settings.pair.shortest <= middle <= settings.pair.longest:
        middle = settings.pair.expected   # a cut of a wider window: its middle says nothing of the lengths asked for now
    told: list[tuple[str, str, Text]] = []
    for sample in samples:
        check()
        numbers, texts = look_at(sample, settings, middle)
        found.samples.append(numbers)
        told += ((sample.label, *one) for one in texts)
    said = said_once(of_two_markers(told, {one["label"]: one.get("primers", 0.0) + (one.get("turned", 0.0) if settings.both_directions else 0.0)
                                           for one in found.samples}))
    for kind, text, values, labels in said:
        shown = labels if len(labels) <= 6 else [*labels[:5], Text("{count} more", count=len(labels) - 5)]
        (found.problems if kind == "problem" else found.warnings).append(Text(text, samples=shown, **values))
    amiss = {label for kind, *_, labels in said if kind == "problem" for label in labels}
    others = [sample for sample in samples if not sample.control and sample.label not in amiss]
    if amiss and others:
        found.problems.append(Text("The other samples are in order and can be analysed without these: {count}", count=len(others)))
    its = settings.pair.gene == "ITS"
    if name == reference.WHOLE and not its:
        found.warnings.append(Text("The reference {name} is not cut for these primers. The whole genes are compared: this takes "
                                   "more memory and time, and the names may be a little less sure", name=manifest["id"]))
    if fungi := reference.only_fungi(manifest):
        found.warnings.append(fungi)
    if settings.region and not itsx_here():
        found.problems.append(Text("This Linux has no perl, or a perl without its usual modules, and ITSx needs it. Install perl, or do not "
                                   "cut off the genes beside the ITS region"))
    free, need = available_mb(), max(entry["sintax_mb"] + 200, ITSX_MB * job.threads if settings.region else 0)
    if job.memory_mb:
        free = min(free, job.memory_mb)
    if need > free:
        said = {"need": (need / 1024, 1), "free": (free / 1024, 1)}
        found.problems.append(Text("The analysis needs about {need} GiB of memory, and {free} GiB may be used. Close other programs", **said) if its else
                              Text("The reference needs about {need} GiB of memory, and {free} GiB may be used. Close other programs, "
                                   "or cut the reference for these primers", **said))
    need, room = disk_need(samples, at_once(job), bool(settings.region)), planning_room(job.work)
    if need + FLOOR > room.free:
        found.problems.append(Text("The files between the steps need about {need} GiB of the Linux disk; {free} GiB can be written there, "
                                   "and {floor} GiB of them stay free", need=gib(need), free=gib(room.free), floor=gib(FLOOR)))
    results = disk_room(job.out)
    if results.free < FLOOR:  # the results themselves are small; below this the guard would stop the work
        found.problems.append(Text("The disk of the results folder has {free} GiB left, and {floor} GiB of it must stay free: {folder}",
                                   free=gib(results.free), floor=gib(FLOOR), folder=str(job.out)))
    if job.krona and not charts_here():     # it was the last step that failed, after all the work
        found.chart = False
        found.warnings.append(Text("This Linux has no perl, or a perl without its usual modules: the Krona chart is left out"))
    if not any(sample.control for sample in samples):
        found.warnings.append(Text("There is no negative control among the samples: what came from the reagents or the air cannot be "
                                   "told from what was in the samples"))
    if confounded(samples):
        found.warnings.append(Text("Every group was sequenced in runs of its own. A difference between the groups cannot be told from "
                                   "a difference between the runs"))
    return found


def of_two_markers(told: list[tuple[str, str, Text]], begin: dict[str, float]) -> list[tuple[str, str, Text]]:
    """What was said of each sample, when they are of one library with the copies of two pairs of primers: their shares differ from sample to
    sample, and one with few copies of the chosen pair (`begin`: {sample: the share of its reads}) is no reason to stop."""
    both, found = {one.values["pair"] for _, _, one in told if one.text == OTHERS_LEFT.text}, []
    for label, kind, one in told:
        if both and begin[label] >= FEW and (one.text == NO_PRIMERS.text or one.text == OTHERS_BEGIN.text and one.values["pair"] in both):
            kind, one = "warning", Text(OTHERS_LEFT.text, pair=one.values["pair"]) if one.values else REST_LEFT
        found.append((label, kind, one))
    return found


def said_once(told: list[tuple[str, str, Text]]) -> list[tuple[str, str, dict, list[str]]]:
    """[(problem or warning, words, what stands in them, samples)] of what was said of each sample. The reads of one run may have 250 letters in
    one sample and 251 in the next: what follows from that is said once, with the smallest of the numbers that are within ten."""
    found: list[tuple[str, str, list[dict], list[str]]] = []
    for label, kind, one in told:
        for other, words, values, labels in found:
            if (other, words) == (kind, one.text) and all(max(column) - min(column) <= 10 if isinstance(column[0], int) else len(set(column)) == 1
                                                          for column in zip(*(each.values() for each in (*values, one.values)))):
                break
        else:
            values, labels = [], []
            found.append((kind, one.text, values, labels))
        labels.append(label)
        if one.values not in values:
            values.append(one.values)
    return [(kind, words, {key: min(each[key] for each in values) for key in values[0]}, labels) for kind, words, values, labels in found]


def confounded(samples: list[Sample]) -> bool:
    """Whether the groups are known by the runs alone: several of both, and no run with two groups."""
    given = {(sample.run, sample.group) for sample in samples if sample.run and sample.group and not sample.control}
    runs = [run for run, _ in given]
    return len(set(runs)) > 1 and len({group for _, group in given}) > 1 and len(set(runs)) == len(runs)


def available_mb() -> int:
    return int(Path("/proc/meminfo").read_text().split("MemAvailable:")[1].split()[0]) // 1024


def unpacked(path: Path) -> int:
    """About how large a file of reads is without gzip: qualities make most of it, and they pack 3 to 6 times."""
    with path.open("rb") as stream:
        return path.stat().st_size * (6 if stream.read(2) == b"\x1f\x8b" else 1)


def disk_need(samples: list[Sample], together: int, its: bool = False) -> int:
    """Bytes on the Linux disk: the samples in work hold their cut and merged reads, every finished one its different
    sequences, and those are joined once more; `its`: and cut to the ITS region."""
    sizes = sorted((sum(map(unpacked, sample.files)) for sample in samples), reverse=True)
    return 2 * sum(sizes[:together]) + sum(sizes) + (sum(sizes) // 2 if its else 0)


def at_once(job: Job) -> int:
    """How many samples are worked on at a time: a thread each, and not more than the memory holds."""
    largest = max(sum(map(unpacked, sample.files)) for sample in job.samples)
    free = min(available_mb(), job.memory_mb or 1 << 30)
    return max(1, min(job.threads, len(job.samples), int(0.7 * free * (1 << 20) / (100 * (1 << 20) + largest))))


# --- the work ------------------------------------------------------------------------------------------------------

def run(job: Job, programs: Programs, findings: Findings, manifest: dict, check: Callable[[], None],
        say: Callable[[Text, float | None], None]) -> tuple[Path, dict]:
    """The whole analysis; returns its folder and run.json."""
    started, samples, settings = datetime.now(timezone.utc), job.samples, job.settings
    job.out.mkdir(parents=True, exist_ok=True)
    clear_left(job.work)
    folder = job.work / f"{started:%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}"
    folder.mkdir(parents=True)
    staging = job.out / f".{folder_name(job.name)}{UNFINISHED}{uuid.uuid4().hex[:8]}"
    guard = DiskGuard([job.work, job.out], programs.stop)
    try:
        with exclusive_file(folder / ".lock"):
            (folder / STAGING).write_text(str(staging.absolute()), encoding="utf-8")
            guard.start()
            say(Text("Checking the reference…"), None)
            name = reference.used(manifest, settings.pair)
            database = reference.verify(job.reference, manifest, name)
            say(Text("Cutting the primers off and merging the pairs…"), 0.0)
            route.every_sample(programs, folder, samples, settings, at_once(job), lambda number, sample: say(
                Text("{sample}: {good} of {reads} reads are good", sample=sample.label, good=sample.counts["good"],
                     reads=sample.counts["reads"]), number / len(samples)))
            check()
            route.together(programs, folder, samples, settings, job.threads, lambda text, share=None: say(text, share))
            check()
            say(Text("Naming the sequences…"), None)
            route.names(programs, folder, database, settings, job.threads)
            reference.verify(job.reference, manifest, name)  # nor was it changed while it was read
            check()
            found = route.read_found(folder, samples, settings, manifest["ranks"])
            tables.take_out(found, samples, settings)
            staging.mkdir()
            say(Text("Writing the tables…"), None)
            about = f"{manifest['name']} {manifest['version']} ({name})"
            tables.write_tables(staging, found, samples, settings, about)
            sample_table.write(staging / "samples.tsv", samples)
            steps = {file: sha256_file(folder / file) for file in kept(settings)}
            _write_commands(staging / "commands.sh", programs, samples, settings, database)
            say(Text("Comparing the samples…"), 0.0)
            compared = compare(staging, found, samples, settings, check, lambda share: say(Text("Comparing the samples…"), share))
            compared["notes"] += many_lost(samples)
            if unknown := tables.of_no_asv(found, settings):
                compared["notes"].append(Text("No ASV has these names, which were to be left out: {names}", names=unknown))
            krona = _krona(programs, folder, staging, found, samples, settings) if job.krona and findings.chart and found.asvs else None
            record = {"schema_version": 1, "program": NAME, "version": display_version(), "version_pep440": __version__, "name": job.name,
                      "started_utc": started.isoformat(), "finished_utc": datetime.now(timezone.utc).isoformat(), "threads": job.threads,
                      "settings": asdict(settings), "usual_settings_changed": changed(settings),
                      "reference": {**{key: manifest[key] for key in ("id", "gene", "name", "version", "source", "licence", "citation")},
                                    "used": name, **{key: manifest["files"][name][key] for key in ("file", "sha256", "sequences")}},
                      "programs": programs.packages, "samples": [
                          {"label": sample.label, "inside": f"s{number}", "group": sample.group, "run": sample.run, "negative_control": sample.control,
                           "reads": sample.pins, "counts": sample.counts} for number, sample in enumerate(samples, 1)],
                      "sequences": {**found.pool, "asvs": len(found.asvs), "asvs_kept": sum(not asv.gone for asv in found.asvs),
                                    "chimeras": len(found.chimeras)},
                      "compared": {"samples": [samples[place].label for place in compared["compared"]], "depth": compared["depth"],
                                   "groups": plain_tests(compared["tests"])},
                      "warnings": [str(text) for text in [*findings.warnings, *compared["notes"]]], "steps": steps, "krona": krona,
                      "commands": programs.commands}
            (staging / "report.html").write_text(report.page(_page_data(job, record, manifest, found, compared, findings), job.language),
                                                 encoding="utf-8", newline="\n")
            (staging / "README.txt").write_text(readme(settings, tables.table_ranks(found.ranks, settings)), encoding="utf-8", newline="\n")
            record["files"] = {path.relative_to(staging).as_posix(): sha256_file(path) for path in sorted(staging.rglob("*")) if path.is_file()}
            (staging / "run.json").write_text(json.dumps(record, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
                                              encoding="utf-8", newline="\n")
            check()
            for path in staging.rglob("*"):
                if path.is_file():
                    with path.open("r+b") as stream:
                        os.fsync(stream.fileno())
            return publish(staging, job.out, job.name, check, say), record
    except BaseException:
        programs.stop()
        if guard.low is not None:
            raise RuntimeError(low_space_message(guard.low)) from None
        raise
    finally:
        guard.close()
        _clear(folder)


def many_lost(samples: list[Sample]) -> list[Text]:
    """What is said when many pairs could not be merged; a negative control often has nothing else."""
    lost = [sample.label for sample in samples if len(sample.files) == 2 and not sample.control
            and sample.counts["not merged"] >= max(1, MANY_LOST * sample.counts["primers"])]
    return [Text("A quarter of the pairs or more could not be merged and are lost. When the second reads are poor towards their end, cut them "
                 "shorter; organisms whose region is longer than both reads together are lost in any case: {samples}", samples=lost)] if lost else []


def folder_name(name: str) -> str:
    """The name of an analysis as a folder: letters of any script stay, what Windows does not allow goes."""
    return re.sub(r"_+", "_", re.sub(r'[\\/:*?"<>|\s\x00-\x1f\x7f]', "_", name)).strip("._")[:60] or NAME


def publish(staging: Path, out: Path, name: str, check: Callable[[], None], say: Callable[[Text, float | None], None]) -> Path:
    """The results get their name. Windows does not rename a folder while a program has a file of it open, and OneDrive or an
    antivirus looks into new files at once: so much work is not given up for that before a minute has passed."""
    base = f"{folder_name(name)}_{datetime.now():%Y%m%d-%H%M%S}"
    target, number = out / base, 2
    for _ in range(HELD * 2):
        while target.exists():
            target, number = out / f"{base}_{number}", number + 1
        try:
            rename_new(staging, target)
            return target
        except OSError as error:
            if target.exists():     # another analysis of this name ended in this very instant
                continue
            if not isinstance(error, PermissionError):
                raise
            say(Text("Another program holds a file of the results (OneDrive, an antivirus). Waiting…"), None)
        time.sleep(0.5)
        check()
    raise GenusError("The results are ready, but their folder cannot get its name: another program has a file of it open. Close what may "
                     "look into {folder} and begin again", folder=str(out))


def plain_tests(tests: dict) -> dict:
    """The tests of the groups as JSON can hold them. Pseudo-F is infinite when the samples inside the groups are
    the same (the report says «∞» there), and `Infinity` is no JSON: a reader that holds to the standard would
    refuse the whole record. It is `null` there, and the record is written with nothing else out of JSON's reach."""
    return {name: {**test, "f": test["f"] if math.isfinite(test["f"]) else None} for name, test in tests.items()}


def clear_left(work: Path) -> None:
    """Deletes what a killed analysis left. An analysis writes where its results are once it holds its lock. A folder with the lock alone is of
    one that begins just now, and the lock may still be free: it was taken for a dead one, and of several begun at once one ended with
    «already owned by a running worker». After an hour nobody begins there any more."""
    for folder in work.iterdir() if work.is_dir() else []:
        if folder.is_symlink():
            continue    # a link is no folder of an analysis of ours: what it points at is nobody's to delete here
        with suppress(OSError):
            if (folder / STAGING).is_file() or time.time() - (folder / ".lock").stat().st_mtime > 3600:
                _clear(folder)


def _clear(folder: Path) -> None:
    """Deletes a folder of the work whose analysis is over (its lock is free) and the unfinished results it names. What cannot be deleted
    now, because Windows or a program of that analysis still holds it, is deleted by the next one: the name of the results stays, and
    the lock goes last."""
    lock, named = folder / ".lock", folder / STAGING
    with suppress(JobError, OSError):
        with exclusive_file(lock):
            for path in folder.iterdir():
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path, ignore_errors=True)
                elif path not in (lock, named):
                    path.unlink()
            if named.is_file():
                staging = Path(named.read_text(encoding="utf-8"))
                if staging.name.startswith(".") and UNFINISHED in staging.name and staging.is_dir():
                    shutil.rmtree(staging)
                named.unlink()
        lock.unlink()
        folder.rmdir()


def changed(settings: Settings) -> dict:
    """The settings that are not the usual ones: {name: [now, usual]}, of those that are of use for the gene."""
    usual = {item.name: item.default for item in fields(Settings) if item.name != "pair" and settings.pair.gene in item.metadata["genes"]}
    found = {name: [getattr(settings, name), value] for name, value in usual.items() if getattr(settings, name) != value}
    known = primers.PAIRS.get(settings.pair.key)
    if known and (known.shortest, known.longest) != (settings.pair.shortest, settings.pair.longest):
        found["length"] = [f"{settings.pair.shortest}-{settings.pair.longest}", f"{known.shortest}-{known.longest}"]
    return found


def _write_commands(path: Path, programs: Programs, samples: list[Sample], settings: Settings, database: Path) -> None:
    starts = programs.starts()
    text = ["#!/bin/sh", "# The same analysis by hand: run this in an empty folder on Linux. Of what it leaves, " + ", ".join(kept(settings)),
            "# have the SHA-256 that run.json gives them under «steps». The names in the published tables are the user's own.", "set -e"]
    text += [f"{name}() {{ {starts[name]} \"$@\"; }}" for name in ("cutadapt", "vsearch", *(["itsx"] if settings.region else []))]
    for number, sample in enumerate(samples, 1):
        text += [f"ln -s {shlex.quote(str(source.resolve()))} {link}" for source, link in zip(sample.files, route.links(number, sample))]
    text.append(f"ln -s {shlex.quote(str(database.resolve()))} {route.reference_link(database)}")
    path.write_text("\n".join([*text, *(record["command"] for record in programs.commands)]) + "\n", encoding="utf-8", newline="\n")


def _krona(programs: Programs, folder: Path, staging: Path, found: route.Found, samples: list[Sample], settings: Settings) -> dict:
    """krona.html: a chart of every sample, from the kept reads and the names that count."""
    sets = []
    for place, sample in enumerate(samples):
        reads: dict[tuple, int] = {}
        for asv in found.asvs:
            if not asv.gone and asv.reads[place]:
                path = tuple(name for _, name in route.names_that_count(asv, settings))
                reads[path] = reads.get(path, 0) + asv.reads[place]
        if reads:
            (folder / f"s{place + 1}.krona").write_text(
                "".join("\t".join([str(count), *path]) + "\n" for path, count in sorted(reads.items())), encoding="utf-8", newline="\n")
            sets.append((f"s{place + 1}.krona", sample.label))
    if not sets:
        return {}
    middle = NAME if len(sets) > 1 else chart_middle(sets[0][1])      # the first ring is the domain; as in MetaPool's charts
    record = programs("the Krona chart", folder, "krona", "-o", "krona.html", "-n", middle,
                      *(f"{name},{shown}" for (name, _), shown in zip(sets, chart_sets(label for _, label in sets))))
    programs.commands.remove(record)  # it reads what is written here from the tables, not a file of the steps
    shutil.copyfile(folder / "krona.html", staging / "krona.html")
    return {"command": record["command"], "data": "for every sample its kept reads by the names that count (asv_table.tsv)"}


# --- the samples compared ------------------------------------------------------------------------------------------

def compare(staging: Path, found: route.Found, samples: list[Sample], settings: Settings, check: Callable[[], None],
            progress: Callable[[float], None]) -> dict:
    """Diversity within the samples and between them, its files, and what report.html shows of it."""
    kept = [asv for asv in found.asvs if not asv.gone]
    counts = [[asv.reads[place] for asv in kept] for place in range(len(samples))]
    totals = [sum(row) for row in counts]
    notes, none = [], [sample.label for sample, total in zip(samples, totals) if not total]
    enough = [place for place, sample in enumerate(samples) if not sample.control and totals[place] >= max(settings.sample_reads, settings.depth, 1)]
    few = [samples[place].label for place in range(len(samples)) if not samples[place].control and place not in enough and totals[place]]
    if few:
        notes.append(Text("Too few reads were kept to compare these samples with the others (below {count}): {samples}",
                          count=max(settings.sample_reads, settings.depth), samples=few))
    if none:
        notes.append(Text("No read was kept of: {samples}", samples=none))
    depth = settings.depth or min((totals[place] for place in enough), default=0)
    done = {"compared": enough, "depth": depth if enough else 0, "draws": settings.draws, "beta": None, "tests": {}, "notes": notes,
            "alpha": {}, "curves": {place: diversity.curve(counts[place]) for place, sample in enumerate(samples)
                                    if not sample.control and totals[place]}}
    tables.write(staging / "rarefaction.tsv", ["sample", "reads", "expected_asvs"],
                 ([samples[place].label, reads, f"{expected:.2f}"] for place, points in done["curves"].items() for reads, expected in points))
    if not enough:
        return done
    calls = iter(range(settings.draws + 1))

    def step() -> None:
        check()
        progress(next(calls, settings.draws) / settings.draws)
    alphas, distances = diversity.rarefied([counts[place] for place in enough], depth, settings.draws, settings.seed, step)
    done["alpha"] = dict(zip(enough, alphas))
    names = ("observed", "shannon", "simpson", "evenness")
    tables.write(staging / "alpha.tsv", ["sample", "group", "run", "reads", "depth", *names, *(f"{name}_all_reads" for name in names)],
                 ([samples[place].label, samples[place].group, samples[place].run, totals[place], depth, *(f"{one[name]:.4f}" for name in names),
                   *(f"{diversity.alpha(counts[place])[name]:.4f}" for name in names)] for place, one in zip(enough, alphas)))
    if len(enough) < 3:
        notes.append(Text("To see how alike the samples are, at least three of them are needed with {count} reads each",
                          count=max(settings.sample_reads, settings.depth)))
        return done
    beta, labels, groups = staging / "beta", [samples[place].label for place in enough], [samples[place].group for place in enough]
    beta.mkdir()
    done["beta"] = {}
    tested = [place for place, group in enumerate(groups) if group and groups.count(group) > 1]
    alone = sorted({group for group in groups if group and groups.count(group) == 1})
    if alone and len(set(groups) - {""}) > 1:
        notes.append(Text("A group of one sample cannot be tested: {groups}", groups=alone))
    for name, matrix in distances.items():
        places, shares = diversity.pcoa(matrix)
        done["beta"][name] = {"places": [[round(value, 6) for value in one[:2]] for one in places], "shares": shares[:2],
                              "distances": [[round(value, 4) for value in row] for row in matrix]}
        tables.write(beta / f"{name}.tsv", ["sample", *labels], ([label, *(f"{value:.6f}" for value in row)] for label, row in zip(labels, matrix)))
        tables.write(beta / f"{name}_axes.tsv", ["sample", *(f"axis_{number} ({100 * share:.1f}%)" for number, share in enumerate(shares, 1))],
                     ([label, *(f"{value:.6f}" for value in one)] for label, one in zip(labels, places)))
        if len({groups[place] for place in tested}) > 1:
            done["tests"][name] = diversity.permanova([[matrix[one][two] for two in tested] for one in tested],
                                                      [groups[place] for place in tested], settings.permutations, settings.seed, check)
    if done["tests"]:
        tables.write(beta / "permanova.tsv", ["distance", "groups", "samples", "pseudo_f", "r2", "p", "permutations", "all_ways_tried", "smallest_p_possible"],
                     ([name, "; ".join(f"{group}: {count}" for group, count in test["groups"].items()), test["samples"], f"{test['f']:.6g}",
                       f"{test['r2']:.6f}", f"{test['p']:.6f}", test["permutations"], "yes" if test["exact"] else "no", f"{test['least']:.6f}"]
                      for name, test in done["tests"].items()))
    return done


# --- the page ------------------------------------------------------------------------------------------------------

def _page_data(job: Job, record: dict, manifest: dict, found: route.Found, compared: dict, findings: Findings) -> dict:
    samples, settings, pair = job.samples, job.settings, job.settings.pair
    kept = sorted((asv for asv in found.asvs if not asv.gone), key=lambda asv: -asv.total)
    controls = [place for place, sample in enumerate(samples) if sample.control]
    others = [place for place, sample in enumerate(samples) if not sample.control]

    def largest(asv):
        return max(((asv.reads[place], samples[place].counts["asvs"]) for place in others if samples[place].counts["asvs"]),
                   key=lambda one: one[0] / one[1], default=(0, 0))
    in_controls = sorted((asv for asv in found.asvs if any(asv.reads[place] for place in controls)),
                         key=lambda asv: -sum(asv.reads[place] for place in controls))
    path = lambda asv: "; ".join(name for _, name in route.names_that_count(asv, settings))
    used, reads = record["reference"], [sample.group for sample in samples if not sample.control]
    cut_for = "" if used["used"] == reference.WHOLE else f" ({used['used']})"
    primers_said = f"{pair.names} {pair.forward} / {pair.reverse}".strip()
    texts = {item.name: Text(route.about(item, pair.gene)) for item in fields(Settings) if item.name != "pair"}
    texts["length"] = Text("Letters between the primers")
    shown = lambda value: (Text("yes") if value else Text("no")) if isinstance(value, bool) else str(value)
    not_usual = [Text("{setting}: {value} (usual: {usual})", setting=texts[name], value=shown(now), usual=shown(usual)) if usual != "" else
                 joined([texts[name], now], ": ") for name, (now, usual) in record["usual_settings_changed"].items()]
    versions = {name: about["version"] for name, about in record["programs"].items()}
    counted = [Text("from a support of {value}", value=(settings.support, 2))]
    if settings.names_species:
        counted.append(Text("a species only if a sequence of it is at least {share} the same as the ASV", share=Percent(settings.species_identity, 1)))
    return {"name": job.name, "paired": len(samples[0].files) == 2, "gene": settings.gene, "region": bool(settings.region),
            "parts": report.parts(settings),
            "subtitle": f"{NAME} {display_version()}, {datetime.now():%Y-%m-%d %H:%M}, {pair.region if pair.key != primers.CUSTOM else primers_said}, "
                        f"{manifest['name']} {manifest['version']}",
            "samples": [{"label": sample.label, "group": sample.group, "control": int(sample.control), "counts": sample.counts,
                         "curve": [[reads, round(expected, 2)] for reads, expected in compared["curves"].get(place, [])],
                         "alpha": compared["alpha"].get(place)} for place, sample in enumerate(samples)],
            "groups": sorted(set(reads)), "asv_count": len(kept),
            "genera": len({name for asv in kept for rank, name in route.names_that_count(asv, settings) if rank == "genus"}),
            "ranks": {rank: tables.by_rank(found, samples, rank, settings) for rank in tables.table_ranks(found.ranks, settings)},
            "notes": [*findings.warnings, *compared["notes"]], "krona": bool(record["krona"]),
            "compared": compared["compared"], "depth": compared["depth"], "draws": compared["draws"], "beta": compared["beta"], "tests": compared["tests"],
            "controls": {"labels": [samples[place].label for place in controls], "rows": [
                (asv.name, tables.named(asv, settings)[0], [asv.reads[place] for place in controls],
                 sum(asv.reads[place] > 0 for place in others), largest(asv), tables.more_in_controls(asv, controls, others))
                for asv in in_controls]} if controls else None,
            "asvs": [(asv.name, tables.named(asv, settings)[0], path(asv), *tables.named(asv, settings)[1:], asv.total,
                      sum(reads > 0 for reads in asv.reads), asv.nearest) for asv in kept[:report.SHOWN_ASVS]],
            "how": [(Text("Reference"), f"{used['name']} {used['version']}{cut_for}, {used['licence']}, {used['source']}"),
                    (Text("Primers"), Text("cut off before") if settings.primers_cut else primers_said),
                    *([(Text("ITS region"), Text("{region}: ITSx cut off what the reads have of the genes beside it", region=settings.region)
                        if settings.region else Text("the reads as they are between the primers"))] if pair.gene == "ITS" else []),
                    (Text("Programs"), ", ".join([f"cutadapt {versions['cutadapt']}", *([f"ITSx {versions['itsx']}"] if settings.region else []),
                                                  f"VSEARCH {versions['vsearch']} (UNOISE3, UCHIME3, SINTAX)"])),
                    (Text("Settings"), joined(not_usual, "; ") if not_usual else Text("all as usual")),
                    (Text("Names count"), joined(counted, "; ")),
                    (Text("By hand"), Text("every command is in commands.sh, every number behind this page in the tables of the folder"))],
            "cite": [manifest["citation"]] if manifest["citation"] else []}
