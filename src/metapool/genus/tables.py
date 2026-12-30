"""What is taken out of the table of ASVs, the account of every read, and the tables that are published.

Every table is UTF-8 text with tabs, one line of titles, no quoting: a name never holds a tab (the labels of the samples
are cleaned, the databases' names have none).
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
import re

from metapool.genus.reference import RANKS
from metapool.genus.route import Asv, Found, Sample, Settings, names_that_count
from metapool.genus.words import Text

BETWEEN = re.compile(r"[\t\r\n]+")   # what stands between the cells of a table and the lines of it

PROKARYOTES = {"Bacteria", "Archaea"}
# Why a read is not in the table, in the order of the steps: (key in Sample.counts, what filters.tsv says).
LEFT = (("no primers", "the primers were not found"), ("too short", "too short once the primers were cut off"),
        ("not merged", "the two reads of the pair could not be merged"), ("poor", "too many expected errors or letters N"),
        ("chimeras", "chimeras: two genes joined by the PCR"), ("near nothing", "near no ASV: errors and rare sequences"),
        ("chloroplast", "chloroplasts (plants, pollen, algae)"), ("mitochondria", "mitochondria"),
        ("other domain", "neither Bacteria nor Archaea"), ("no domain", "not named even to a domain"),
        ("few reads", "ASVs with fewer reads than was asked for"),
        ("contaminant", "found more often in negative controls than in samples"))
TAKEN_OUT = tuple(key for key, _ in LEFT[6:])  # these take out whole ASVs
TABLE_RANKS = ("phylum", "class", "order", "family", "genus")


def take_out(found: Found, samples: list[Sample], settings: Settings) -> None:
    """Marks the ASVs that leave the table, each with one reason, and closes the account of every sample."""
    controls = [place for place, sample in enumerate(samples) if sample.control]
    others = [place for place, sample in enumerate(samples) if not sample.control]
    for asv in found.asvs:
        named = dict(names_that_count(asv.places, settings.support))
        if settings.organelles and named.get("o") == "Chloroplast":
            asv.gone = "chloroplast"
        elif settings.organelles and named.get("f") == "Mitochondria":
            asv.gone = "mitochondria"
        elif settings.other_domains and "d" not in named:
            asv.gone = "no domain"
        elif settings.other_domains and named["d"] not in PROKARYOTES:
            asv.gone = "other domain"
        elif asv.total < settings.asv_reads:
            asv.gone = "few reads"
        elif settings.contaminants and more_in_controls(asv, controls, others):
            asv.gone = "contaminant"
    for place, sample in enumerate(samples):
        counts = sample.counts
        counts["not merged"], counts["poor"] = counts["primers"] - counts["merged"], counts["merged"] - counts["good"]
        for key in TAKEN_OUT:
            counts[key] = sum(asv.reads[place] for asv in found.asvs if asv.gone == key)
        counts["kept"] = sum(asv.reads[place] for asv in found.asvs if not asv.gone)
        if counts["reads"] != counts["kept"] + sum(counts[key] for key, _ in LEFT) or min(counts.values()) < 0:
            raise RuntimeError(f"The reads of {sample.label} do not add up: {counts}")


def more_in_controls(asv: Asv, controls: list[int], others: list[int]) -> bool:
    """Whether the ASV has reads in a larger share of the negative controls than of the samples: what decontam's
    prevalence method takes for a contaminant at its threshold of 0.5."""
    if not controls or not others:
        return False
    share = [sum(asv.reads[place] > 0 for place in places) / len(places) for places in (controls, others)]
    return share[0] > share[1]


def present(asv: Asv, place: int, kept: int, settings: Settings) -> bool:
    """Whether the ASV counts as present in a sample: a few reads may be a neighbour's of the same run."""
    reads = asv.reads[place]
    # The share is reckoned as it is shown, or an ASV of exactly the share asked for would fail it: 0.07 % of
    # 100 000 reads is 7000.000000000001 when the percentage is multiplied out. Where nothing was kept there is no
    # share, and the reads alone say it: a negative control may hold nothing but the contaminant that was taken out.
    return reads >= settings.present_reads and (not kept or 100 * reads / kept >= settings.present_percent)


def named(asv: Asv, support: float) -> tuple[str, str, tuple[str, str, float] | None]:
    """(the last name that counts, its rank, the first name that does not count: its rank, itself, its support)."""
    sure = names_that_count(asv.places, support)
    rest = [place for place in asv.places[len(sure):] if place[0] != "s"]
    guess = (RANKS[rest[0][0]], rest[0][1], rest[0][2]) if rest else None
    return (sure[-1][1], RANKS[sure[-1][0]], guess) if sure else ("", "", guess)


def without(rank: str, name: str) -> Text:
    """What reads are called that have no name at the rank: by the last name they have."""
    if not name:
        return Text("no name")
    return {"phylum": Text("{name}, phylum unknown", name=name), "class": Text("{name}, class unknown", name=name),
            "order": Text("{name}, order unknown", name=name), "family": Text("{name}, family unknown", name=name),
            "genus": Text("{name}, genus unknown", name=name)}[rank]


def by_rank(found: Found, samples: list[Sample], rank: str, support: float) -> list[tuple[str | Text, str, list[int]]]:
    """(name at the rank, the path down to it, reads in every sample) of the kept ASVs, most reads first. ASVs without a
    name at the rank go under the last name they have."""
    letters = "".join(RANKS)
    wanted = next(letter for letter, name in RANKS.items() if name == rank)
    rows: dict[tuple, list[int]] = {}
    for asv in found.asvs:
        if asv.gone:
            continue
        sure = tuple((letter, name) for letter, name in names_that_count(asv.places, support)
                     if letters.index(letter) <= letters.index(wanted))
        row = rows.setdefault(sure, [0] * len(samples))
        for place, reads in enumerate(asv.reads):
            row[place] += reads
    named = [(sure[-1][1] if sure and sure[-1][0] == wanted else without(rank, sure[-1][1] if sure else ""), "; ".join(name for _, name in sure), row)
             for sure, row in rows.items()]
    return sorted(named, key=lambda item: (-sum(item[2]), item[1], str(item[0])))


# --- the files -----------------------------------------------------------------------------------------------------

def write(path: Path, titles: Iterable, rows: Iterable[Iterable]) -> None:
    # A tab or a line break inside a value (the name of a reference, a sample's own name) would give that row a
    # column more than the titles have, or break it in two: in a table they are what stands between the cells.
    clean = lambda value: BETWEEN.sub(" ", "" if value is None else str(value))
    with path.open("x", encoding="utf-8", newline="\n") as out:
        for row in (titles, *rows):
            out.write("\t".join(clean(value) for value in row) + "\n")


def percent(part: int, whole: int, digits: int = 4) -> str:
    return f"{100 * part / whole:.{digits}f}" if whole else ""


def write_tables(folder: Path, found: Found, samples: list[Sample], settings: Settings, database: str) -> None:
    labels, support = [sample.label for sample in samples], settings.support
    kept = [asv for asv in found.asvs if not asv.gone]
    with (folder / "asv.fasta").open("x", encoding="ascii", newline="\n") as out:
        out.writelines(f">{asv.name}\n{asv.letters}\n" for asv in kept)
    write(folder / "asv_table.tsv", ["asv", *labels, "taxonomy"],
          ([asv.name, *asv.reads, "; ".join(name for _, name in names_that_count(asv.places, support))] for asv in kept))

    def in_samples(asv: Asv) -> list[int]:
        return [sum(reads > 0 for reads in asv.reads),
                sum(present(asv, place, sample.counts["kept"], settings) for place, sample in enumerate(samples))]
    ranks = [letter for letter in RANKS if any(place[0] == letter for asv in found.asvs for place in asv.places)]
    titles = [title for letter in ranks for title in (RANKS[letter] + (" (not confirmed)" if letter == "s" else ""),
                                                      RANKS[letter] + "_support")]
    rows = []
    for asv in found.asvs:
        places = {letter: (name, f"{share:.2f}") for letter, name, share in asv.places}
        name, rank, guess = named(asv, support)
        rows.append([asv.name, len(asv.letters), asv.total, *in_samples(asv), "kept" if not asv.gone else f"taken out: {asv.gone}",
                     name, rank, "{} {} ({:.2f})".format(*guess) if guess else "",
                     *(value for letter in ranks for value in places.get(letter, ("", ""))), database])
    write(folder / "taxonomy.tsv", ["asv", "letters", "reads", "samples_with_reads", "samples_where_present", "state", "name",
                                    "rank", f"next_name_below_{support:g}", *titles, "reference"], rows)

    write(folder / "reads.tsv", ["sample", "group", "run", "negative_control", "reads", "with_primers", "merged", "good", "in_asvs",
                                 "kept", "kept_percent", "asvs", "asvs_present"],
          ([sample.label, sample.group, sample.run, "yes" if sample.control else "",
            *(sample.counts[key] for key in ("reads", "primers", "merged", "good", "asvs", "kept")),
            percent(sample.counts["kept"], sample.counts["reads"], 2), sum(asv.reads[place] > 0 for asv in kept),
            sum(present(asv, place, sample.counts["kept"], settings) for asv in kept)] for place, sample in enumerate(samples)))
    out = [("reads (pairs) of the files", "", "reads"), ("kept", len(kept), "kept")]
    also = {"poor": ", or another length than the region has"} if len(samples[0].files) == 1 else {}  # nothing is merged: step 3 looks at the length
    gone = [(text + also.get(key, ""), len(found.chimeras) if key == "chimeras" else sum(asv.gone == key for asv in found.asvs)
             if key in TAKEN_OUT else "", key) for key, text in LEFT]
    write(folder / "filters.tsv", ["what", "asvs", "reads", "percent", *labels],
          ([text, asvs, sum(sample.counts[key] for sample in samples),
            percent(sum(sample.counts[key] for sample in samples), sum(sample.counts["reads"] for sample in samples), 3),
            *(sample.counts[key] for sample in samples)] for text, asvs, key in (out[0], *gone, out[1])))

    taxa = folder / "taxa"
    taxa.mkdir()
    for rank in TABLE_RANKS:
        rows = by_rank(found, samples, rank, support)
        write(taxa / f"{rank}_reads.tsv", [rank, *labels, "path"], ([name, *reads, path] for name, path, reads in rows))
        write(taxa / f"{rank}_percent.tsv", [rank, *labels, "path"],
              ([name, *(percent(number, sample.counts["kept"]) for number, sample in zip(reads, samples)), path]
               for name, path, reads in rows))
    if any(sample.control for sample in samples):
        _write_controls(folder / "controls.tsv", found, samples, settings)


def _write_controls(path: Path, found: Found, samples: list[Sample], settings: Settings) -> None:
    """Every ASV with a read in a negative control, beside what the samples have of it."""
    controls = [place for place, sample in enumerate(samples) if sample.control]
    others = [place for place, sample in enumerate(samples) if not sample.control]
    inside = [sample.counts["asvs"] for sample in samples]
    rows = []
    for asv in sorted(found.asvs, key=lambda asv: -sum(asv.reads[place] for place in controls)):
        if any(asv.reads[place] for place in controls):
            shares = [asv.reads[place] / inside[place] if inside[place] else 0.0 for place in others]
            rows.append([asv.name, named(asv, settings.support)[0], *(asv.reads[place] for place in controls),
                         *(percent(asv.reads[place], inside[place]) for place in controls),
                         sum(asv.reads[place] > 0 for place in controls), sum(asv.reads[place] > 0 for place in others),
                         f"{100 * max(shares, default=0.0):.4f}", "yes" if more_in_controls(asv, controls, others) else "no",
                         "taken out: " + asv.gone if asv.gone else "kept"])
    labels = [samples[place].label for place in controls]
    write(path, ["asv", "name", *(f"reads: {label}" for label in labels), *(f"percent: {label}" for label in labels),
                 f"controls_with_it_of_{len(controls)}", f"samples_with_it_of_{len(others)}", "largest_percent_in_a_sample",
                 "more_often_in_controls", "state"], rows)
