"""From the reads to the ASVs, their counts and their names: the nine steps of docs/amplicon_design.md, section 3.

    each sample by itself, several at once
      1  cutadapt    cuts the primers off; a pair without both of them leaves
      2  VSEARCH     merges the two reads of a pair (one thread: docs/vsearch_merge_fault.md)
      3  VSEARCH     leaves out reads with too many expected errors
      4  VSEARCH     equal reads become one sequence with its number
    all samples together
         ITSx        only for the ITS: of every sequence the region alone, without the genes beside it
      5  VSEARCH     the same over the samples
      6  VSEARCH     UNOISE3: which sequences are real (ASVs) and which are errors of them
      7  VSEARCH     UCHIME3: chimeras, two genes joined by the PCR
      8  VSEARCH     counts the reads of every sample for the ASVs and the chimeras together
      9  VSEARCH     SINTAX: a name for every ASV, with its support, from the reference
         VSEARCH     only for the ITS: what of the reference is nearest to every ASV; a species is named by both

Inside, the samples are s1, s2…: VSEARCH cuts names at blanks and semicolons, and samples whose names were cut to the
same letters would become one column without a word. Every read is counted at the step where it leaves.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, fields
import json
import math
import os
from pathlib import Path
import re
import shlex

from metapool.engines.kaiju.registry import sha256_file
from metapool.genus.genes import GENES, Gene
from metapool.genus.primers import Pair, linked, reverse_complement
from metapool.genus.tools import Programs
from metapool.genus.words import GenusError, Text

IDENTITY = "0.97"  # step 8: how near a read must be to an ASV or a chimera to be counted for it
# VSEARCH takes qualities up to 93, so it would read the old encoding, 31 too high, without a word. No sequencer gives more
# than 60, and up to there the same reads give the same bytes.
QUALITIES = ("--fastq_qmax", 60)
UNCUT = 100_000  # letters, more than a read has: cutadapt cuts R2 like R1 unless R2 is given a length of its own
ROUNDED = 0.005 + 1e-9  # how far a share may be from the two digits SINTAX prints of it
COMMAS = re.compile("[,;，、；]")     # no name of a database has one; the last three are those of Chinese and Japanese keyboards
# The nearest sequences of the reference: at least so much like the ASV over nine tenths of it, the best of the first hundred that are.
# An ASV that is near nothing has a line too, with * for the sequence: one without a line was lost.
NEAREST = ("--id", "0.8", "--query_cov", "0.9", "--maxaccepts", 100, "--maxrejects", 500, "--top_hits_only", "--output_no_hits", "--notrunclabels")


def out_of_range(setting: Text, low, high, value) -> GenusError:
    return GenusError("{setting}: from {low} to {high}, not {value}", setting=setting, low=str(low), high=str(high), value=str(value))


def _setting(default, low, high, text, part=None, genes=tuple(GENES), otherwise=()):
    """`genes`: those it is of use for; `otherwise`: {gene: another text for it}."""
    return field(default=default, metadata={"low": low, "high": high, "text": text, "part": part, "genes": genes, "otherwise": dict(otherwise)})


def about(item, gene: str) -> str:
    """What a setting is, for the reads of this gene."""
    return item.metadata["otherwise"].get(gene, item.metadata["text"])


@dataclass(frozen=True)
class Settings:
    """What can be set, with the usual values (section 6 of the design says why these). The window shows the texts beside the
    fields, under the names of the parts: a part goes on until the next one."""
    pair: Pair
    primers_cut: bool = _setting(False, None, None, "the primers were cut off already, by whoever made the reads", "Primers")
    both_directions: bool = _setting(False, None, None, "a part of the pairs (or reads) runs the other way, the reverse primer first: use these too")
    primer_errors: float = _setting(0.1, 0.0, 0.3, "errors allowed in a primer, as a share of its letters")
    primer_overlap: int = _setting(3, 1, 20, "letters of the other primer at the end of a read that are enough to cut it off")
    shortest_read: int = _setting(50, 1, 500, "a read shorter than this after the primers are cut off is left out")
    length_1: int = _setting(0, 0, 1000, "cut R1 to so many letters (0: do not)")
    length_2: int = _setting(0, 0, 1000, "cut R2 to so many letters (0: do not)")
    overlap: int = _setting(10, 5, 200, "letters in which the two reads of a pair must overlap", "Pairs and quality")
    differences: int = _setting(10, 0, 100, "different letters allowed in the overlap")
    staggered: bool = _setting(True, None, None, "merge pairs whose reads run past each other")
    expected_errors: float = _setting(1.0, 0.1, 10.0, "expected errors allowed in a merged read")
    unknown_letters: int = _setting(0, 0, 20, "letters N allowed in a merged read")
    genes_cut: bool = _setting(True, None, None, "cut off what the reads have of the genes beside the ITS region (ITSx)", "ITS region", ("ITS",))
    shortest_region: int = _setting(50, 32, 500, "a shorter ITS region is left out", genes=("ITS",))
    least_reads: int = _setting(8, 1, 1000, "a sequence with fewer reads in all samples together is not taken for real", "Errors and chimeras")
    alpha: float = _setting(2.0, 0.5, 10.0, "UNOISE3's alpha: larger keeps more rare neighbours of frequent sequences")
    chimera_ratio: float = _setting(16.0, 1.0, 100.0, "a chimera's parents have at least so many times more reads")
    support: float = _setting(0.8, 0.5, 1.0, "support from which a name counts", "Names and what is left out")
    species_identity: float = _setting(98.5, 0.0, 100.0, "a species is named when the ASV is at least so much like a sequence of it, % "
                                       "(0: no species)", genes=("ITS",))
    organelles: bool = _setting(True, None, None, "leave out chloroplasts and mitochondria", genes=("16S", "18S"))
    other_domains: bool = _setting(True, None, None, "leave out what is neither Bacteria nor Archaea", otherwise={
        "18S": "leave out what is not a eukaryote", "ITS": "leave out what is not a fungus"})
    leave_out: str = _setting("", None, None, "leave out the ASVs with one of these names, commas between them", otherwise={
        "18S": "leave out the ASVs with one of these names, commas between them; for example Metazoa: animals, the host among them"})
    contaminants: bool = _setting(False, None, None, "leave out ASVs found more often in negative controls than in samples")
    asv_reads: int = _setting(0, 0, 100000, "leave out ASVs with fewer reads in all samples together")
    present_percent: float = _setting(0.1, 0.0, 10.0, "an ASV counts as present in a sample from this share of its reads, %")
    present_reads: int = _setting(10, 1, 100000, "to count as present in a sample, an ASV must have at least so many reads there")
    sample_reads: int = _setting(1000, 0, 10000000, "a sample with fewer reads takes no part in the comparison of samples", "Comparing the samples")
    depth: int = _setting(0, 0, 10000000, "reads drawn from every sample to compare them (0: as many as the smallest has)")
    draws: int = _setting(100, 1, 10000, "how many times they are drawn")
    permutations: int = _setting(999, 99, 99999, "permutations of the test of the groups")
    seed: int = _setting(1, 1, 2147483647, "seed of everything drawn at random")

    def __post_init__(self):
        for item in fields(self):
            low, high, value = item.metadata.get("low"), item.metadata.get("high"), getattr(self, item.name)
            if low is not None and not low <= value <= high:
                raise out_of_range(Text(about(item, self.pair.gene)), low, high, value)

    @property
    def gene(self) -> Gene:
        return GENES[self.pair.gene]

    @property
    def region(self) -> str:
        """What ITSx is to find in the reads; nothing when they have no part of the genes beside the ITS, or are taken as they are."""
        return self.pair.beside if self.genes_cut else ""

    @property
    def shortest(self) -> int:
        """The fewest letters between the primers. Where these stand at the ends of the ITS region, what lies between them is the region."""
        return max(self.pair.shortest, self.shortest_region) if self.pair.at_the_ends else self.pair.shortest

    @property
    def names_species(self) -> bool:
        return self.pair.gene == "ITS" and self.species_identity > 0

    @property
    def left_out(self) -> dict[str, str]:
        """The names whose ASVs were asked to be left out: {as they are compared: as they were written}."""
        return {as_compared(name): name.strip() for name in COMMAS.split(self.leave_out) if name.strip()}

    def options(self) -> list[str]:
        """What is not usual, as the command line takes it; only what is of use for the gene."""
        found = []
        for item in fields(self):
            value = getattr(self, item.name)
            if item.name != "pair" and value != item.default and self.pair.gene in item.metadata["genes"]:
                name = item.name.replace("_", "-")
                if isinstance(value, bool):
                    found.append("--no-" + name if item.default else "--" + name)
                else:       # a text may begin with a dash, and would be taken for an option of its own
                    found += [f"--{name}={value}"] if isinstance(value, str) else ["--" + name, str(value)]
        return found


def as_compared(name: str) -> str:
    """A name as people write it and as a database does: Apis mellifera, apis_mellifera."""
    return "_".join(name.replace("_", " ").split()).casefold()


@dataclass
class Sample:
    """One sample as the user gave it; `counts` is filled as its reads go through the steps."""
    label: str
    files: tuple[Path, ...]  # R1 and R2, or one file whose reads hold both primers
    group: str = ""
    run: str = ""
    control: bool = False
    given: tuple[str, ...] = ()  # the paths as they were typed
    pins: list[dict] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)

    def __post_init__(self):
        self.given = self.given or tuple(map(str, self.files))


@dataclass
class Asv:
    name: str
    letters: str
    places: list[tuple[str, str, float]]  # (rank, name, support)
    reads: list[int]                      # in every sample
    gone: str = ""                        # why it was taken out of the table
    nearest: tuple[float, str, int] | None = None   # how much it is like the nearest sequence of the reference, % (cut to two digits), the last name of
    #                                                 that, and how many species have sequences as near
    confirmed: bool = False               # its species is that of a nearest sequence, and near enough

    @property
    def total(self) -> int:
        return sum(self.reads)


@dataclass
class Found:
    asvs: list[Asv]
    chimeras: dict[str, list[int]]  # their reads in every sample
    pool: dict[str, int]            # of all samples together: different sequences, those too rare to be judged…
    ranks: tuple[str, ...] = ()     # those of the reference, from the first down


# --- one sample ----------------------------------------------------------------------------------------------------

def links(number: int, sample: Sample) -> list[str]:
    """The names under which the steps read the files of a sample; cutadapt tells gzip by the name."""
    found = []
    for mate, path in enumerate(sample.files, 1):
        with path.open("rb") as stream:
            found.append(f"s{number}_{mate}.fastq" + (".gz" if stream.read(2) == b"\x1f\x8b" else ""))
    return found


def reference_link(reference: Path) -> str:
    return "reference.fa" + (".gz" if reference.suffix == ".gz" else "")


def primers_off(settings: Settings, paired: bool) -> list:
    """What cutadapt is told in step 1: the primers, then the rest."""
    forward, reverse = settings.pair.forward, settings.pair.reverse
    if paired and settings.primers_cut:
        told = ["-a", reverse_complement(reverse), "-A", reverse_complement(forward)]
    elif paired:
        told = ["-a", linked(forward, reverse), "-A", linked(reverse, forward), "--discard-untrimmed"]
    elif settings.primers_cut:
        told = []
    else:  # -g: both primers must be there, so every read goes from one to the other
        told = ["-g", linked(forward, reverse), "--discard-untrimmed"]
    told += ["-e", settings.primer_errors, "-O", settings.primer_overlap, "--minimum-length", settings.shortest_read]
    if settings.length_1:
        told += ["-l", settings.length_1]
    if paired:
        told += ["--pair-filter=any"]
        if settings.length_1 or settings.length_2:
            told += ["-L", settings.length_2 or UNCUT]
    if settings.both_directions and not settings.primers_cut:
        told += ["--revcomp"]  # a pair is tried as it is and with its reads exchanged, a single read also turned round
    return told


def one_sample(programs: Programs, folder: Path, number: int, sample: Sample, settings: Settings) -> None:
    """Steps 1-4: s<number>.unique.fa, and in `counts` the reads left after each step."""
    name, paired, before = f"s{number}", len(sample.files) == 2, [_state(path) for path in sample.files]
    sample.pins = [{"file": path.name, "path": str(path), "size_bytes": size, "sha256": sha256_file(path)}
                   for path, (size, _) in zip(sample.files, before)]
    linked_as = links(number, sample)
    for path, link in zip(sample.files, linked_as):
        os.symlink(path.resolve(), folder / link)

    def failed(said: str) -> GenusError:
        if "paired" in said or "more reads" in said:
            return GenusError("{sample}: the two files do not hold the same reads in the same order. Take them as they came from the "
                              "sequencer ({said})", sample=sample.label, said=_last(said))
        return GenusError("{sample}: its reads cannot be read to the end; a file is damaged or was cut short. Copy it again ({said})",
                          sample=sample.label, said=_last(said))

    counts, report = sample.counts, f"{name}.cutadapt.json"
    trimmed = [f"{name}.{mate}.fq" for mate in range(1, len(linked_as) + 1)]
    programs("cut the primers off", folder, "cutadapt", *primers_off(settings, paired), "--json", report, "-o", trimmed[0],
             *(["-p", trimmed[1]] if paired else []), *linked_as, sample=name, failed=failed)
    found = json.loads((folder / report).read_text(encoding="utf-8"))["read_counts"]
    (folder / report).unlink()
    if [_state(path) for path in sample.files] != before:  # their SHA-256 would be of something else than what was read
        raise GenusError("{sample}: its files were changed while they were read. Begin again when nothing writes to them", sample=sample.label)
    counts["reads"], counts["primers"] = found["input"], found["output"]
    counts["too short"] = found["filtered"]["too_short"] or 0
    counts["no primers"] = counts["reads"] - counts["primers"] - counts["too short"]

    if paired:
        merged = f"{name}.merged.fq"
        programs("merge the pairs", folder, "vsearch", "--fastq_mergepairs", trimmed[0], "--reverse", trimmed[1],
                 "--threads", 1, "--fastq_minovlen", settings.overlap, "--fastq_maxdiffs", settings.differences,
                 *(["--fastq_allowmergestagger"] if settings.staggered else []),
                 "--fastq_minmergelen", settings.shortest, "--fastq_maxmergelen", settings.pair.longest,
                 *QUALITIES, "--relabel", "r", "--relabel_keep", "--sample", name, "--fastqout", merged, sample=name,
                 failed=old_qualities(sample))
        _remove(folder, trimmed)
        names, window = [], []
        counts["merged"] = lines(folder / merged) // 4
    else:
        merged, counts["merged"] = trimmed[0], counts["primers"]
        names = [*QUALITIES, "--relabel", "r", "--relabel_keep", "--sample", name]
        window = ["--fastq_minlen", settings.shortest, "--fastq_maxlen", settings.pair.longest]
    programs("leave out poor reads", folder, "vsearch", "--fastq_filter", merged, "--fastq_maxee", settings.expected_errors,
             "--fastq_maxns", settings.unknown_letters, *window, *names, "--fasta_width", 0, "--fastaout",
             f"{name}.filtered.fa", sample=name, failed=old_qualities(sample))
    _remove(folder, [merged])
    counts["good"] = lines(folder / f"{name}.filtered.fa") // 2
    programs("equal reads of a sample", folder, "vsearch", "--derep_fulllength", f"{name}.filtered.fa", "--sizeout",
             "--fasta_width", 0, "--output", f"{name}.unique.fa", sample=name)
    _remove(folder, [f"{name}.filtered.fa"])


def every_sample(programs: Programs, folder: Path, samples: list[Sample], settings: Settings, threads: int,
                 done: Callable[[int, Sample], None]) -> None:
    """Steps 1-4 for all samples, `threads` of them at once. The first that fails stops the others."""
    with ThreadPoolExecutor(min(threads, len(samples))) as pool:
        jobs = {pool.submit(one_sample, programs, folder, number, sample, settings): sample
                for number, sample in enumerate(samples, 1)}
        try:
            for number, job in enumerate(as_completed(jobs), 1):
                job.result()
                done(number, jobs[job])
        except BaseException:
            for job in jobs:
                job.cancel()
            programs.stop()
            raise


# --- all samples ---------------------------------------------------------------------------------------------------

def nothing_to_name(samples: list[Sample], settings: Settings) -> GenusError:
    total = {key: sum(sample.counts[key] for sample in samples) for key in ("reads", "primers", "merged", "good")}
    return GenusError("No sequence has {count} reads in all samples together, so there is nothing to name. Of {reads} reads "
                      "(pairs) {primers} had the primers, {merged} were merged and {good} were good enough",
                      count=settings.least_reads, **total)


def region_alone(programs: Programs, folder: Path, samples: list[Sample], settings: Settings, threads: int,
                 say: Callable[..., None]) -> None:
    """ITSx: of whole.fa the ITS region alone, samples.fa. A read in which it is not found leaves here: another gene, a chimera, or an
    organism whose genes ITSx's models of fungi do not know."""
    good = sum(sample.counts["good"] for sample in samples)
    if not good:
        raise nothing_to_name(samples, settings)
    looking = Text("Looking for the ITS region in the reads…")
    say(looking)
    programs("cut the region out", folder, "itsx", "--region", settings.region, "--forward", settings.pair.forward, "--reverse", settings.pair.reverse,
             "--shortest", settings.shortest_region, "--threads", threads, "whole.fa", "samples.fa", share=lambda share: say(looking, share))
    if not (folder / "samples.fa").stat().st_size:
        raise GenusError("ITSx found no region {region} of at least {shortest} letters in the {count} reads that were good enough. Check the "
                         "pair of primers, and whether these are reads of the ITS", region=settings.region, shortest=settings.shortest_region, count=good)
    if not parts_of(folder / "whole.fa", folder / "samples.fa"):     # else a wrong number would be taken for reads without the region
        raise RuntimeError("What was cut out of the reads is not a part of these reads")
    _remove(folder, ["whole.fa"])


def parts_of(whole: Path, parts: Path) -> bool:
    """Whether every sequence of `parts` is a piece of the one in `whole` with the same label: in the same order, none twice."""
    source = fasta(whole)
    return all(any(label == own and letters in text.upper() for own, text in source) for label, letters in fasta(parts))


def together(programs: Programs, folder: Path, samples: list[Sample], settings: Settings, threads: int,
             say: Callable[..., None]) -> None:
    """Steps 5-8: asv.fa, chimeras.fa and table.tsv. `say` takes a text and, where it is known, the share that is done."""
    many = ("--threads", threads)
    join(programs, folder, [f"s{number}.unique.fa" for number in range(1, len(samples) + 1)], "whole.fa" if settings.region else "samples.fa")
    _remove(folder, [f"s{number}.unique.fa" for number in range(1, len(samples) + 1)])
    if settings.region:
        region_alone(programs, folder, samples, settings, threads, say)
    say(Text("Telling the real sequences from errors and chimeras…"))
    programs("equal reads of all samples", folder, "vsearch", "--derep_fulllength", "samples.fa", "--sizein", "--sizeout",
             "--fasta_width", 0, "--output", "unique.fa")
    programs("denoise", folder, "vsearch", "--cluster_unoise", "unique.fa", "--minsize", settings.least_reads,
             "--unoise_alpha", settings.alpha, "--sizein", "--sizeout", "--fasta_width", 0, "--relabel", "ASV",
             "--centroids", "denoised.fa", *many)
    if not (folder / "denoised.fa").stat().st_size:
        raise nothing_to_name(samples, settings)
    programs("find chimeras", folder, "vsearch", "--uchime3_denovo", "denoised.fa", "--abskew", settings.chimera_ratio,
             "--sizein", "--sizeout", "--fasta_width", 0, "--nonchimeras", "asv.fa", "--chimeras", "chimeras.fa", *many)
    join(programs, folder, ["asv.fa", "chimeras.fa"], "known.fa")
    say(Text("Counting the reads of every sample…"))
    programs("count the reads", folder, "vsearch", "--usearch_global", "samples.fa", "--db", "known.fa", "--id", IDENTITY,
             "--sizein", "--otutabout", "table.tsv", *many)


def names(programs: Programs, folder: Path, reference: Path, settings: Settings, threads: int) -> None:
    """Step 9: taxonomy.tsv, its lines in order (several threads write them in any); and nearest.tsv, where species are named."""
    link = reference_link(reference)
    os.symlink(reference.resolve(), folder / link)
    programs("name the sequences", folder, "vsearch", "--sintax", "asv.fa", "--db", link, "--sintax_cutoff", settings.support,
             "--sintax_random", "--randseed", settings.seed, "--tabbedout", "names.tsv", "--threads", threads)
    in_order(programs, folder, "names.tsv", "taxonomy.tsv")
    if settings.names_species:
        programs("find the nearest sequences", folder, "vsearch", "--usearch_global", "asv.fa", "--db", link, *NEAREST,
                 "--userfields", "query+target+ids+alnlen", "--userout", "near.tsv", "--threads", threads)
        in_order(programs, folder, "near.tsv", "nearest.tsv")


def in_order(programs: Programs, folder: Path, rows: str, ordered: str) -> None:
    (folder / ordered).write_bytes(b"".join(sorted((folder / rows).read_bytes().splitlines(True))))
    programs.note("order the names", f"LC_ALL=C sort {rows} > {ordered}")


def read_found(folder: Path, samples: list[Sample], settings: Settings, ranks: dict[str, str]) -> Found:
    """What the steps left, put together; the numbers must agree with each other. `ranks`: {letter: rank} of the reference."""
    order = {f"s{number}": place for place, number in enumerate(range(1, len(samples) + 1))}
    with (folder / "table.tsv").open(encoding="ascii") as source:
        columns = [order[name] for name in next(source).rstrip("\n").split("\t")[1:]]
        if len(columns) != len(set(columns)):
            raise RuntimeError("The table of counts names a sample twice")
        table = {}
        for line in source:
            name, *numbers = line.rstrip("\n").split("\t")
            # A row cut short (a file written to the end of the disk, a program killed) would leave the samples
            # after the tear at nought, and their reads would be counted as «near nothing» without a word.
            if name in table or len(numbers) != len(columns):
                raise RuntimeError(f"The table of counts: the row of {name} is not of this table")
            row = table[name] = [0] * len(samples)
            for column, number in zip(columns, numbers):
                row[column] = int(number)
                if row[column] < 0:
                    raise RuntimeError(f"The table of counts: {name} has fewer than no reads")
    votes = {}
    for line in (folder / "taxonomy.tsv").read_text(encoding="utf-8").splitlines():
        asked, voted, _, accepted = (line + "\t\t\t").split("\t")[:4]
        places = [re.fullmatch(r"([a-z]):(.*)\(([\d.]+)\)", item) for item in voted.split(",") if item]
        if asked.split(";")[0] in votes:
            raise RuntimeError(f"SINTAX names {asked} twice")
        places = as_cut([(place[1], place[2], float(place[3])) for place in places], accepted, settings.support)
        if ",".join(f"{letter}:{name}" for letter, name in accepted_names(places, settings.support)) != accepted:
            raise RuntimeError(f"SINTAX's names of {asked} are read in two ways: {voted} and {accepted}")
        votes[asked.split(";")[0]] = [(ranks[letter], name, share) for letter, name, share in places]
    nothing = [0] * len(samples)
    # VSEARCH writes repeats (AAAAAAAAAAA) in small letters; they are letters of the sequence as the others are
    asvs = [Asv(label.split(";")[0], letters.upper(), votes.get(label.split(";")[0], []), table.get(label.split(";")[0], nothing))
            for label, letters in fasta(folder / "asv.fa")]
    chimeras = {label.split(";")[0]: table.get(label.split(";")[0], nothing) for label, _ in fasta(folder / "chimeras.fa")}
    if set(table) - {asv.name for asv in asvs} - set(chimeras):
        raise RuntimeError("The table of counts names sequences that are not there")
    if set(votes) != {asv.name for asv in asvs}:   # a file cut short: an ASV without its names is taken for one of no domain
        raise RuntimeError("SINTAX did not name every sequence, or named one that is not there")
    if settings.names_species:
        read_nearest(folder / "nearest.tsv", asvs, settings, ranks)
    sizes = [int(label.split(";size=")[1].split(";")[0]) for label, _ in fasta(folder / "unique.fa")]
    with_region = reads_of_the_samples(folder / "samples.fa", order) if settings.region else [sample.counts["good"] for sample in samples]
    for place, sample in enumerate(samples):
        sample.counts["region"] = with_region[place]
        sample.counts["no region"] = sample.counts["good"] - with_region[place]
        sample.counts["asvs"] = sum(asv.reads[place] for asv in asvs)
        sample.counts["chimeras"] = sum(row[place] for row in chimeras.values())
        sample.counts["near nothing"] = with_region[place] - sample.counts["asvs"] - sample.counts["chimeras"]
        if sample.counts["near nothing"] < 0 or sample.counts["no region"] < 0:
            raise RuntimeError(f"{sample.label}: more reads were counted than there are")
    if sum(sizes) != sum(with_region):
        raise RuntimeError("Reads were lost between the samples and all samples together")
    rare = [size for size in sizes if size < settings.least_reads]
    return Found(asvs, chimeras, {"different sequences": len(sizes), "too rare": len(rare), "reads of the too rare": sum(rare)},
                 tuple(ranks.values()))


def reads_of_the_samples(path: Path, order: dict[str, int]) -> list[int]:
    """How many reads of every sample a FASTA of all samples has; `order`: {name inside: place}."""
    found = [0] * len(order)
    for label, _ in fasta(path):
        found[order[label.split(";sample=")[1].split(";")[0]]] += int(label.split(";size=")[1].split(";")[0])
    return found


def read_nearest(path: Path, asvs: list[Asv], settings: Settings, ranks: dict[str, str]) -> None:
    """What of the reference is nearest to every ASV. Several sequences may be equally near: the species counts when one of them has it,
    for SINTAX, which draws among them, was sure of it already. The likeness is counted from the letters that are the same and the length
    of the alignment, as VSEARCH does: it prints one digit of it, and 129 of 131 would pass for 98.5 %."""
    letter = next((letter for letter, rank in ranks.items() if rank == "species"), "")
    near: dict[str, list[tuple[float, dict[str, str]]]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        asked, target, same, length = line.split("\t")
        found = near.setdefault(asked.split(";")[0], [])
        if target != "*":
            places = [place.partition(":") for place in target.partition(";tax=")[2].rstrip(";").split(",")]
            found.append((100 * int(same) / int(length), {place[0]: place[2] for place in places}))
    if near.keys() != {asv.name for asv in asvs}:
        raise RuntimeError("VSEARCH did not say what is nearest to every ASV, or named one that is not there")
    for asv in asvs:
        found = near[asv.name]
        if found:
            likeness = found[0][0]
            if any(one != likeness for one, _ in found):
                raise RuntimeError(f"VSEARCH gives sequences of different likeness as the nearest to {asv.name}")
            accepted, names = dict(accepted_names(asv.places, settings.support)), [one for _, one in found]
            own = {place: accepted[rank] for place, rank in ranks.items() if rank in accepted}
            # cut and not rounded: what is not enough for a species must not look as if it were
            asv.nearest = math.floor(100 * likeness + 1e-7) / 100, shown_of(names, own), len({one[letter] for one in names if letter in one})
            asv.confirmed = letter in own and likeness >= settings.species_identity and any(one.get(letter) == own[letter] for one in names)


def shown_of(names: list[dict[str, str]], own: dict[str, str]) -> str:
    """The last name of the sequence to be shown among equally near ones ({letter of the rank: name}): of those that agree most with the ASV's
    own names the ones named furthest, and of these the name that most of them have. A yeast and a palm may stand there side by side with one
    and the same ITS: somebody's palm had the yeast on it."""
    def worth(one: dict[str, str]) -> tuple[int, int]:
        return sum(one.get(letter) == name for letter, name in own.items()), len(one)
    most = max(map(worth, names))
    last = Counter(list(one.values())[-1] for one in names if worth(one) == most)
    return min(last, key=lambda name: (-last[name], name))


def as_cut(places: list[tuple[str, str, float]], accepted: str, support: float) -> list[tuple[str, str, float]]:
    """The names with shares that say what SINTAX itself accepted. It prints two digits of a share and compares the whole of
    it: 43 draws of 54 are printed 0.80 and are below 0.8. (Of its hundred draws only those count that find a sequence with
    two words in common; with a small reference, or for a sequence far from all of it, there are fewer.)"""
    taken, shares = len(accepted.split(",")) if accepted else 0, []
    for place, (letter, name, share) in enumerate(places):
        if abs(share - support) <= ROUNDED:
            share = max(share, support) if place < taken else min(share, math.nextafter(support, 0.0))
        shares.append((letter, name, share))
    return shares


def accepted_names(places: list[tuple[str, str, float]], support: float) -> list[tuple[str, str]]:
    """From the domain down to the first rank below the support, as SINTAX itself cuts them."""
    found = []
    for letter, name, share in places:
        if share < support:
            break
        found.append((letter, name))
    return found


def names_that_count(asv: Asv, settings: Settings) -> list[tuple[str, str]]:
    """What an ASV is called, (rank, name) from the first down: the accepted names to the genus. The support of a species says nothing by
    itself: when the database lacks the right one, SINTAX is sure of its neighbour (docs/amplicon_design.md, 3.2). So for the 16S and
    the 18S it is never one of them, and stands in taxonomy.tsv alone, as not confirmed; for the ITS it is when the ASV is also near
    enough to a sequence of that species."""
    return [(rank, name) for rank, name in accepted_names(asv.places, settings.support) if rank != "species" or settings.names_species and asv.confirmed]


# --- small things --------------------------------------------------------------------------------------------------

def join(programs: Programs, folder: Path, parts: list[str], whole: str) -> None:
    """cat parts… > whole, and the line in the record."""
    with (folder / whole).open("xb") as out:
        for part in parts:
            with (folder / part).open("rb") as source:
                while block := source.read(1 << 22):
                    out.write(block)
    programs.note("join files", f"cat {shlex.join(parts)} > {shlex.quote(whole)}")


def _state(path: Path) -> tuple[int, int]:
    found = path.stat()
    return found.st_size, found.st_mtime_ns


def lines(path: Path) -> int:
    count = 0
    with path.open("rb") as source:
        while block := source.read(1 << 22):
            count += block.count(b"\n")
    return count


def fasta(path: Path):
    """(label, letters) of a FASTA with every sequence on one line, as VSEARCH writes it here."""
    with path.open(encoding="ascii") as source:
        for label in source:
            yield label[1:].rstrip("\n"), next(source).rstrip("\n")


def _remove(folder: Path, files: list[str]) -> None:
    for name in files:
        (folder / name).unlink()


def _last(said: str) -> str:
    return said.strip().splitlines()[-1][:300] if said.strip() else ""


def old_qualities(sample: Sample) -> Callable[[str], GenusError | None]:
    def failed(said: str) -> GenusError | None:
        if "above qmax" in said:
            return GenusError("{sample}: the qualities of its reads are in the encoding of sequencers before 2011 (Phred+64), which "
                              "MetaGenus does not read ({said})", sample=sample.label, said=_last(said))
        return None
    return failed
