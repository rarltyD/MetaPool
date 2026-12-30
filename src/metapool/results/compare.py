"""Compare samples with control samples: e.g. fish against the water it lived in.

The reads and each analysis stay as they are; this only compares finished results
(docs/metacleaner_reads_design.md, option D). For one rank, every taxon's share of
all reads (pairs) of each sample is read from the report's ranks/<rank>.tsv; viruses
are one row there («Viruses», taxid 10239, as in kaiju2table) and are compared as one
taxon. A taxon is then:

  only_sample   found in the samples, in no control;
  enriched      its mean share in the samples is at least `fold` times that in the controls;
  enriched_ns   as enriched, but the test finds it not significant;
  similar       the shares differ less than `fold` times (possibly carried over from the control);
  depleted_ns   as depleted, but not significant;
  depleted      its mean share in the controls is at least `fold` times that in the samples;
  only_control  found in the controls, in no sample;
  few_reads     fewer than `min_reads` reads in the samples and in the controls together.

With at least two samples and two controls a Welch t-test on log10 shares (half a read
added to every count) gives a p-value per taxon and Benjamini-Hochberg q-values; then
enriched/depleted also need q <= alpha. With one sample or one control there is no test,
only the ratio of shares: the result says so. Shares are of all reads of the analysed
file, the same denominator as Krona and the report. A fold difference that is not
significant is said to be so and is not called «similar»: with two replicates of each,
even 19x more in the water is not significant.

Every row also keeps each sample's reads and share (samples first, then controls,
in the order given) and the difference of the mean shares in percentage points; rows of
one category go largest difference first. The control is optional: two samples or more
without one get no categories, only their shares, the largest spread (max - min share)
first. The comparison folder with the comparative Krona is compare_report.py.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
import json
import math
from pathlib import Path

CATEGORIES = ("only_sample", "enriched", "enriched_ns", "similar", "depleted_ns", "depleted", "only_control",
              "few_reads")


@dataclass
class Profile:
    label: str
    total: int
    taxa: dict[str, tuple[str, int, str]] = field(default_factory=dict)  # taxid -> (name, reads, path)


def read_profile(report: str | Path, rank: str, label: str) -> Profile:
    """One sample's reads per taxon at `rank` from its report folder (ranks/<rank>.tsv), and all its reads (summary.json).

    The rows of a rank have every read at least once: the taxa, Viruses, «cannot be assigned» and unclassified. In a taxonomy of
    one's own a taxon can lie inside another of the same rank, and its reads are then in both rows, as in kaiju2table: the rows
    are no count of the reads."""
    table = Path(report) / "ranks" / f"{rank}.tsv"
    total = int(json.loads((Path(report) / "summary.json").read_text(encoding="utf-8"))["objects"])
    taxa, rows = {}, 0
    with table.open(encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream, delimiter="\t"):
            reads = int(row["objects"])
            rows += reads
            # the Viruses row (taxid 10239, no lineage; viruses are one row at every rank,
            # as in kaiju2table) is compared too — water and fish differ in phages as well. The NA rows
            # («cannot be assigned», unclassified) only count in the total.
            if row["taxid"] != "NA" and reads > 0:
                taxa[row["taxid"]] = (row["scientific_name"], reads, row.get("taxon_path", "") or row["scientific_name"])
    if total <= 0:
        raise ValueError(f"{table} has no reads")
    if rows < total:
        raise ValueError(f"{table} does not have every read of the sample")
    return Profile(label, total, taxa)


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction of the regularized incomplete beta function (Numerical Recipes)."""
    tiny, qab, qap, qam = 1e-300, a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 300):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c if abs(1.0 + aa / c) > tiny else tiny
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c if abs(1.0 + aa / c) > tiny else tiny
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-12:
            break
    return h


def _incomplete_beta(a: float, b: float, x: float) -> float:
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    front = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1.0 - x))
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def welch_p(first: list[float], second: list[float]) -> float | None:
    """Two-sided p-value of Welch's t-test; None when it cannot be computed."""
    n1, n2 = len(first), len(second)
    if n1 < 2 or n2 < 2:
        return None
    m1, m2 = sum(first) / n1, sum(second) / n2
    v1 = sum((x - m1) ** 2 for x in first) / (n1 - 1)
    v2 = sum((x - m2) ** 2 for x in second) / (n2 - 1)
    se2 = v1 / n1 + v2 / n2
    if se2 <= 0.0:
        return 1.0 if m1 == m2 else 0.0
    t = (m1 - m2) / math.sqrt(se2)
    df = se2 ** 2 / ((v1 / n1) ** 2 / (n1 - 1) + (v2 / n2) ** 2 / (n2 - 1))
    return _incomplete_beta(df / 2.0, 0.5, df / (df + t * t))


def bh_q(p_values: list[float | None]) -> list[float | None]:
    """Benjamini-Hochberg q-values (None stays None)."""
    tested = sorted((p, i) for i, p in enumerate(p_values) if p is not None)
    q: list[float | None] = [None] * len(p_values)
    running = 1.0
    for rank in range(len(tested), 0, -1):
        p, index = tested[rank - 1]
        running = min(running, p * len(tested) / rank)
        q[index] = running
    return q


def distinct_labels(labels: list[str]) -> list[str]:
    """Equal labels get (2), (3)…, so every sample has its own column. A made-up name never takes a
    label another sample already has: «fish», «fish», «fish (2)» give «fish», «fish (3)», «fish (2)»."""
    texts = [" ".join(str(label).split()) or "sample" for label in labels]
    given = set(texts)
    taken: set[str] = set()
    result = []
    for text in texts:
        name, number = text, 1
        while name in taken:
            number += 1
            name = f"{text} ({number})"
            if name in given:
                name = text  # the name of another sample: try the next number
        taken.add(name)
        result.append(name)
    return result


def compare(samples: list[Profile], controls: list[Profile] | None = None, *, fold: float = 2.0,
            min_reads: int = 10, alpha: float = 0.05) -> dict:
    """Rows per taxon and how the comparison was made.

    With controls every taxon gets a category; rows go by category, then largest difference
    of the mean shares first. Without controls (two samples or more) there are no categories,
    ratios or tests: each sample's share only, largest spread first."""
    controls = list(controls or ())
    if not samples or len(samples) + len(controls) < 2:
        raise ValueError("Choose at least two samples, or a sample and a control")
    # «nan» and «inf» are floats too; they would make every taxon «similar» and comparison.json invalid.
    if not math.isfinite(fold) or fold <= 1.0 or min_reads < 1 or not 0.0 < alpha < 1.0:
        raise ValueError("The fold must be above 1, the reads at least 1 and alpha between 0 and 1")
    profiles = samples + controls
    taxids = sorted({taxid for profile in profiles for taxid in profile.taxa})
    tested = len(samples) >= 2 and len(controls) >= 2

    def log_shares(group: list[Profile], taxid: str) -> list[float]:
        return [math.log10((profile.taxa.get(taxid, ("", 0, ""))[1] + 0.5) * 100.0 / profile.total)
                for profile in group]

    rows = []
    for taxid in taxids:
        name, path = next((p.taxa[taxid][0], p.taxa[taxid][2]) for p in profiles if taxid in p.taxa)
        counts = [profile.taxa.get(taxid, ("", 0, ""))[1] for profile in profiles]
        shares = [count * 100.0 / profile.total for count, profile in zip(counts, profiles)]
        sample_mean = sum(shares[:len(samples)]) / len(samples)
        row = {"taxid": taxid, "name": name, "path": path, "reads": counts, "shares": shares,
               "sample_reads": sum(counts[:len(samples)]), "sample_share": sample_mean,
               "spread": max(shares) - min(shares), "control_reads": None, "control_share": None,
               "difference": None, "ratio": None, "p": None, "q": None, "category": None}
        if controls:
            control_mean = sum(shares[len(samples):]) / len(controls)
            row.update(control_reads=sum(counts[len(samples):]), control_share=control_mean,
                       difference=sample_mean - control_mean,
                       ratio=sample_mean / control_mean if control_mean > 0 else math.inf,
                       p=welch_p(log_shares(samples, taxid), log_shares(controls, taxid)) if tested else None)
        rows.append(row)
    if controls:
        # A share is a quotient, so a taxon exactly `fold` times as frequent can come out a hair below it
        # (1.9999999999999998 for 2): the table would print 2.0000 beside the word «similar».
        above, below = fold * (1.0 - 1e-12), (1.0 + 1e-12) / fold
        for row, q in zip(rows, bh_q([row["p"] for row in rows])):
            row["q"] = q
            significant = q is None or q <= alpha
            if row["sample_reads"] + row["control_reads"] < min_reads:
                row["category"] = "few_reads"
            elif row["control_reads"] == 0:
                row["category"] = "only_sample"
            elif row["sample_reads"] == 0:
                row["category"] = "only_control"
            elif row["ratio"] >= above:
                row["category"] = "enriched" if significant else "enriched_ns"
            elif row["ratio"] <= below:
                row["category"] = "depleted" if significant else "depleted_ns"
            else:
                row["category"] = "similar"
        rows.sort(key=lambda row: (CATEGORIES.index(row["category"]), -abs(row["difference"]), row["taxid"]))
    else:
        rows.sort(key=lambda row: (-row["spread"], -max(row["shares"]), row["taxid"]))
    return {"rows": rows, "tested": tested, "controlled": bool(controls), "samples": [p.label for p in samples],
            "controls": [p.label for p in controls], "labels": distinct_labels([p.label for p in profiles]),
            "roles": ["sample"] * len(samples) + ["control"] * len(controls),
            "objects": [p.total for p in profiles], "fold": fold, "min_reads": min_reads, "alpha": alpha,
            "counts": {category: sum(1 for row in rows if row["category"] == category) for category in CATEGORIES}}


def _number(value: float | None, spec: str) -> str:
    return "" if value is None else format(value, spec)


def method_description(result: dict) -> str:
    """How the categories were decided, for the table header and comparison.json."""
    if not result.get("controlled", bool(result["controls"])):
        return "none (no control): the share of each sample only"
    if result["tested"]:
        return f"Welch t on log10 shares, Benjamini-Hochberg, alpha {result['alpha']}"
    return "none (one sample or one control): ratio of shares only"


def write_table(result: dict, path: str | Path) -> Path:
    """The comparison as TSV (or CSV for a .csv name), with its settings in the header lines.

    After the first eleven columns come the difference and the spread in percentage
    points, then the reads and the share of each sample under its label."""
    path = Path(path)
    delimiter = "," if path.suffix.lower() == ".csv" else "\t"
    labels = result.get("labels") or distinct_labels(result["samples"] + result["controls"])
    with path.open("w", encoding="utf-8", newline="") as stream:
        stream.write(f"# samples: {'; '.join(result['samples'])}\n"
                     f"# controls: {'; '.join(result['controls']) or 'none'}\n")
        stream.write(f"# fold: {result['fold']}; min_reads: {result['min_reads']}; test: {method_description(result)}\n")
        writer = csv.writer(stream, delimiter=delimiter)
        writer.writerow(["category", "taxid", "scientific_name", "percent_reads_samples", "percent_reads_controls",
                         "ratio", "reads_samples", "reads_controls", "p", "q", "taxon_path",
                         "difference_percentage_points", "spread_percentage_points",
                         *labels, *(f"{label} %" for label in labels)])
        for row in result["rows"]:
            ratio = row["ratio"]
            writer.writerow([row["category"] or "", row["taxid"], row["name"], f"{row['sample_share']:.6f}",
                             _number(row["control_share"], ".6f"),
                             "" if ratio is None else "inf" if math.isinf(ratio) else f"{ratio:.4f}",
                             row["sample_reads"], "" if row["control_reads"] is None else row["control_reads"],
                             _number(row["p"], ".6g"), _number(row["q"], ".6g"), row["path"],
                             _number(row["difference"], ".6f"), f"{row['spread']:.6f}",
                             *row["reads"], *(f"{share:.6f}" for share in row["shares"])])
    return path
