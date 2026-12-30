"""Differential check: MetaPool rank tables against real Kaiju helper programs.

For each case a MetaPool report is built from a Kaiju-format classification,
then the pinned upstream kaiju2table (every rank, with and without -e and -u)
and kaiju-addTaxonNames -p run on the same file. Compared: every taxon row
(taxid, name, count), the Viruses / "cannot be assigned" / unclassified rows,
and the full path of every object. Percent strings are not compared (Kaiju
prints float32). Run with native Linux Python, e.g. in WSL:

  python3 -B scripts/check_rank_tables.py --helpers ~/.local/share/metapool/tools/kaiju/1.10.3-helpers-linux-ubuntu24-v1 \
      --output <new folder> [--real-result DIR --real-taxonomy DIR]
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
import random
import shutil
import sqlite3
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_linux_helpers import verify_package
from metapool.results.ranks import SUMMARY_RANKS
from metapool.results.report import build_report

STANDARD = ("superkingdom", "phylum", "class", "order", "family", "genus", "species")


def write_taxonomy(folder: Path, nodes: list[tuple]) -> tuple[Path, Path]:
    folder.mkdir(parents=True)
    (folder / "nodes.dmp").write_text("".join(f"{t}\t|\t{p}\t|\t{r}\t|\t\n" for t, p, r, _ in nodes), encoding="utf-8")
    (folder / "names.dmp").write_text("".join(f"{t}\t|\t{n}\t|\t\t|\tscientific name\t|\n"
                                              for t, _, _, n in nodes if n), encoding="utf-8")
    return folder / "nodes.dmp", folder / "names.dmp"


def write_results(folder: Path, rows: list[tuple]) -> tuple[Path, Path]:
    result, metadata = folder / "classification.tsv", folder / "reads.jsonl"
    with result.open("w", encoding="utf-8", newline="\n") as out, metadata.open("w", encoding="utf-8", newline="\n") as meta:
        for ordinal, (status, taxid) in enumerate(rows, 1):
            object_id = f"mp{ordinal:012d}"
            out.write(f"C\t{object_id}\t{taxid}\t{30 + ordinal % 50}\n" if status == "C" else f"U\t{object_id}\t0\n")
            meta.write(json.dumps({"id": object_id, "ordinal": ordinal, "header1": f"r{ordinal}", "header2": None}) + "\n")
    return result, metadata


def small_case(folder: Path):
    nodes = [(1, 1, "no rank", "root"), (2, 1, "superkingdom", "Bacteria"), (10, 2, "phylum", "P1"),
             (11, 10, "class", "C1"), (12, 11, "order", "O1"), (13, 12, "family", "F1"), (14, 13, "genus", "G1"),
             (15, 14, "species", "S1"), (16, 14, "species", None), (20, 10, "no rank", "NR"), (21, 20, "genus", "G2"),
             (30, 1, "domain", "Archaea"), (31, 30, "species", "A1"),
             (10239, 1, "superkingdom", "Viruses"), (10240, 10239, "species", "V1")]
    rows = [("C", 15), ("C", 15), ("C", 16), ("C", 14), ("C", 21), ("C", 10240), ("C", 10), ("U", 0), ("C", 31)]
    return nodes, rows


def random_case(folder: Path, seed: int = 20261019):
    """Deterministic tree: standard ranks with skipped levels, no-rank nodes, viruses."""
    rng = random.Random(seed)
    nodes = [(1, 1, "no rank", "root"), (10239, 1, "superkingdom", "Viruses")]
    frontier = [(1, -1)]
    next_id = 100
    while frontier and next_id < 1500:
        parent, level = frontier.pop(0)
        for _ in range(rng.randint(1, 4)):
            if level >= len(STANDARD) - 1:
                break
            if rng.random() < 0.15:
                rank, child_level = "no rank", level
            else:
                child_level = min(len(STANDARD) - 1, level + 1 + (rng.random() < 0.2))
                rank = STANDARD[child_level]
            name = None if rng.random() < 0.03 else f"Taxon {next_id}"
            nodes.append((next_id, parent, rank, name))
            frontier.append((next_id, child_level))
            next_id += 1
    for virus in range(5):
        nodes.append((10300 + virus, 10239 if virus < 2 else 10300, "no rank" if virus == 0 else "species", f"Virus {virus}"))
    assignable = [taxid for taxid, _, _, _ in nodes if taxid != 1] + [1]
    rows = [("U", 0) if rng.random() < 0.2 else ("C", rng.choice(assignable)) for _ in range(3000)]
    return nodes, rows


def kaiju2table(helpers: Path, nodes: Path, names: Path, result: Path, rank: str, flags: list[str], out: Path) -> list[dict]:
    argv = [str(helpers / "bin/kaiju2table"), "-t", str(nodes), "-n", str(names), "-r", rank, *flags, "-o", str(out), str(result)]
    completed = subprocess.run(argv, capture_output=True, text=True, timeout=300)
    if completed.returncode:
        raise RuntimeError(f"kaiju2table failed: {completed.stderr}")
    with out.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream, delimiter="\t"))


def compare_case(name: str, folder: Path, helpers: Path, nodes: Path, names: Path, result: Path, metadata: Path) -> dict:
    report = build_report(result, metadata, folder / "report", profile_mode="mem", paired=False, names=names, nodes=nodes)
    db = sqlite3.connect(report / "results.sqlite")
    differences: list[str] = []
    checks = 0
    total, unclassified = db.execute("SELECT count(*), sum(status='U') FROM objects").fetchone()
    for rank in SUMMARY_RANKS:
        for flags in ([], ["-e"], ["-u"]):
            label = f"{rank}{''.join(flags)}"
            upstream = kaiju2table(helpers, nodes, names, result, rank, flags, folder / f"kaiju2table-{label}.tsv")
            ours = {}
            for taxid, objects, taxon in db.execute(
                    "SELECT s.taxid, s.objects, l.name FROM rank_summary s JOIN lineage l USING(taxid) "
                    "WHERE s.rank=? AND s.kind='taxon'", (rank,)):
                ours[str(taxid)] = (taxon, objects)
            footer = dict(db.execute("SELECT kind, objects FROM rank_summary WHERE rank=? AND kind!='taxon'", (rank,)))
            if "-e" in flags:
                for taxid, objects, taxon in db.execute(
                        "SELECT s.taxid, s.objects, l.name FROM rank_summary s JOIN lineage l USING(taxid) "
                        "WHERE s.rank='*' AND s.kind='virus'"):
                    ours[str(taxid)] = (taxon, objects)
            theirs, special = {}, {}
            for row in upstream:
                if row["taxon_id"] == "NA":
                    special[row["taxon_name"]] = int(row["reads"])
                elif row["taxon_name"] == "Viruses" and row["taxon_id"] == "10239" and "-e" not in flags:
                    special["Viruses"] = int(row["reads"])
                else:
                    theirs[row["taxon_id"]] = (row["taxon_name"], int(row["reads"]))
            checks += 1
            if ours != theirs:
                differences.append(f"{label}: taxon rows differ: only ours {sorted(set(ours.items()) - set(theirs.items()))[:5]}, "
                                   f"only kaiju {sorted(set(theirs.items()) - set(ours.items()))[:5]}")
            expected_special = {f"cannot be assigned to a (non-viral) {rank}": footer["above"],
                                "unclassified": footer["unclassified"]}
            if "-e" not in flags:
                expected_special["Viruses"] = footer["viruses"]
            if special != expected_special:
                differences.append(f"{label}: summary rows differ: ours {expected_special}, kaiju {special}")
    named = folder / "kaiju-addTaxonNames-p.tsv"
    completed = subprocess.run([str(helpers / "bin/kaiju-addTaxonNames"), "-t", str(nodes), "-n", str(names), "-p",
                                "-i", str(result), "-o", str(named)], capture_output=True, text=True, timeout=300)
    if completed.returncode:
        raise RuntimeError("kaiju-addTaxonNames failed: " + completed.stderr)
    paths = dict(db.execute("SELECT o.id, l.path FROM objects o JOIN lineage l ON o.status='C' AND l.taxid=o.taxid"))
    taxids = dict(db.execute("SELECT id, taxid FROM objects WHERE status='C'"))
    named_taxa = {int(line.split("|")[0]) for line in names.read_text(encoding="utf-8").splitlines()
                  if "scientific name" in line}
    path_checks = known_divergences = 0
    for line in named.read_text(encoding="utf-8").splitlines():
        fields = line.split("\t")
        if fields[0] != "C":
            continue
        path_checks += 1
        if len(fields) == 4 and taxids.get(fields[1]) not in named_taxa:
            # kaiju-addTaxonNames.cpp:166 writes the line unchanged when the
            # assigned taxid has no scientific name; MetaPool keeps
            # taxonid:N and the path. Counted, not hidden.
            known_divergences += 1
            continue
        if paths.get(fields[1]) != fields[-1]:
            differences.append(f"path {fields[1]}: ours {paths.get(fields[1])!r}, kaiju {fields[-1]!r}")
    db.close()
    return {"case": name, "objects": total, "unclassified": unclassified, "kaiju2table_comparisons": checks,
            "path_comparisons": path_checks,
            "known_divergence_unnamed_assigned_taxon": known_divergences,
            "differences": differences[:50], "difference_count": len(differences)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--helpers", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--real-result", type=Path, help="Folder with classification.tsv and reads.jsonl (a copy)")
    parser.add_argument("--real-taxonomy", type=Path, help="Folder with nodes.dmp and names.dmp")
    args = parser.parse_args()
    manifest = verify_package(args.helpers)
    args.output.mkdir(parents=True, exist_ok=False)
    cases = []
    for name, factory in (("small-synthetic", small_case), ("random-synthetic-seed20261019", random_case)):
        folder = args.output / name
        nodes_list, rows = factory(folder)
        nodes, names = write_taxonomy(folder / "taxonomy", nodes_list)
        result, metadata = write_results(folder, rows)
        cases.append(compare_case(name, folder, args.helpers, nodes, names, result, metadata))
    if args.real_result:
        folder = args.output / "real-v9-copy"
        (folder / "input").mkdir(parents=True)
        # Work on copies: the accepted result and taxonomy are only read.
        for source in (args.real_result / "classification.tsv", args.real_result / "reads.jsonl",
                       args.real_taxonomy / "nodes.dmp", args.real_taxonomy / "names.dmp"):
            shutil.copy2(source, folder / "input" / source.name)
        copy = folder / "input"
        cases.append(compare_case("real-v9-copy", folder, args.helpers, copy / "nodes.dmp", copy / "names.dmp",
                                  copy / "classification.tsv", copy / "reads.jsonl"))
    summary = {"schema_version": 1, "check": "metapool-rank-tables-vs-kaiju-helpers",
               "helpers_build_id": manifest["build_id"], "upstream_commit": manifest["upstream_commit"],
               "cases": cases, "passed": all(case["difference_count"] == 0 for case in cases)}
    (args.output / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({case["case"]: [case["objects"], case["kaiju2table_comparisons"], case["path_comparisons"],
                                     case["difference_count"]] for case in cases}), "passed=" + str(summary["passed"]))
    for case in cases:
        for difference in case["differences"][:10]:
            print(case["case"], difference)


if __name__ == "__main__":
    main()
