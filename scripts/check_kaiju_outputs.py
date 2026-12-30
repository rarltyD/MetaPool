"""Real check of results/kaiju_outputs.py with the installed helper and Krona packages.

For each case (copies of finished results, plus the deterministic random
synthetic case of check_rank_tables.py) a report and the kaiju/ folder are
built in native Linux storage, then checked:

1. kaiju.out has one line per input object, in input order, with the same
   status/taxid/metric as the verified report and Kaiju-normalised names;
2. every summary_<rank>.tsv equals kaiju2table run directly on the internal
   classification.tsv (all columns but the file name);
3. kaiju.names.out paths equal the report lineage (known divergence counted:
   assigned taxon without a scientific name);
4. kaiju.krona sums to the object count (kaiju2krona -u) and krona.html is
   standalone (no external script/style/image).

python3 -B scripts/check_kaiju_outputs.py --helpers DIR --krona DIR --output NATIVE_DIR \
    --case NAME=RESULT_DIR [...] --taxonomy DIR
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_rank_tables import random_case, write_results, write_taxonomy
from install_krona_tools import standalone_problems
from metapool.results.kaiju_outputs import PinnedPackage, Postprocess, build_kaiju_outputs
from metapool.results.ranks import SUMMARY_RANKS
from metapool.results.report import build_report
from metapool.runtime.input import normalized_name


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def table(path: Path) -> list[tuple]:
    with path.open(encoding="utf-8", newline="") as stream:
        return [tuple(row[1:]) for row in csv.reader(stream, delimiter="\t")]


def check_case(name: str, folder: Path, classification: Path, metadata: Path, nodes: Path, names: Path,
               postprocess: Postprocess) -> dict:
    paired = json.loads(metadata.read_text(encoding="utf-8").splitlines()[0])["header2"] is not None
    report = build_report(classification, metadata, folder / "report", profile_mode="mem", paired=paired,
                          names=names, nodes=nodes)
    provenance = build_kaiju_outputs(folder / "kaiju", report=report, classification=classification,
                                     metadata=metadata, nodes=nodes, names=names, postprocess=postprocess,
                                     label="MetaPool check " + name)
    out = folder / "kaiju"
    differences: list[str] = []
    db = sqlite3.connect(report / "results.sqlite")
    expected = [("C", normalized_name(h), str(t), str(m)) if s == "C" else ("U", normalized_name(h), "0")
                for s, h, t, m in db.execute("SELECT status, header1, taxid, metric FROM objects ORDER BY ordinal")]
    actual = [tuple(line.split("\t")) for line in (out / "kaiju.out").read_text(encoding="utf-8").splitlines()]
    if actual != expected:
        differences.append(f"kaiju.out differs ({len(actual)} vs {len(expected)} lines)")
    direct = folder / "direct"
    direct.mkdir()
    for rank in SUMMARY_RANKS:
        reference = direct / f"summary_{rank}.tsv"
        subprocess.run([str(postprocess.helpers.root / "bin/kaiju2table"), "-t", str(nodes), "-n", str(names),
                        "-r", rank, "-o", str(reference), str(classification)], check=True, capture_output=True)
        if table(reference) != table(out / f"summary_{rank}.tsv"):
            differences.append("summary differs: " + rank)
    lineage = dict(db.execute("SELECT taxid, path FROM lineage"))
    named = {int(line.split("|")[0]) for line in names.read_text(encoding="utf-8").splitlines() if "scientific name" in line}
    path_checks = known = 0
    for line in (out / "kaiju.names.out").read_text(encoding="utf-8").splitlines():
        fields = line.split("\t")
        if fields[0] != "C":
            continue
        path_checks += 1
        taxid = int(fields[2])
        if len(fields) == 4 and taxid not in named:
            known += 1
        elif fields[-1] != lineage.get(taxid):
            differences.append(f"path differs for taxid {taxid}")
    db.close()
    krona_total = sum(int(line.split("\t")[0]) for line in (out / "kaiju.krona").read_text(encoding="utf-8").splitlines()
                      if line and not line.startswith("#"))
    unnamed_objects = sum(1 for row in expected if row[0] == "C" and int(row[2]) not in named)
    if krona_total + unnamed_objects != len(expected):
        differences.append(f"kaiju.krona total {krona_total} + unnamed {unnamed_objects} != objects {len(expected)}")
    if provenance["krona_objects_missing_unnamed_taxid"] != unnamed_objects:
        differences.append("provenance does not report the Krona shortfall")
    if unnamed_objects and "NOTE:" not in (out / "README.txt").read_text(encoding="utf-8"):
        differences.append("README does not warn about the Krona shortfall")
    problems = standalone_problems((out / "krona.html").read_text(encoding="utf-8"))
    differences += ["krona.html: " + problem for problem in problems]
    return {"case": name, "paired": paired, "objects": len(expected), "summary_ranks_compared": len(SUMMARY_RANKS),
            "path_comparisons": path_checks, "known_divergence_unnamed_assigned_taxon": known,
            "krona_total": krona_total, "krona_missing_unnamed_taxid": unnamed_objects, "krona_html_bytes": (out / "krona.html").stat().st_size,
            "provenance_files": sorted(provenance["files"]), "differences": differences,
            "passed": not differences}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--helpers", type=Path, required=True)
    parser.add_argument("--krona", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--taxonomy", type=Path, required=True)
    parser.add_argument("--case", action="append", default=[], help="NAME=RESULT_DIR (a finished results folder)")
    args = parser.parse_args()
    postprocess = Postprocess(PinnedPackage(args.helpers, "tools.json", sha(args.helpers / "tools.json"), "kaiju-helper-tools"),
                              PinnedPackage(args.krona, "krona.json", sha(args.krona / "krona.json"), "krona-tools"))
    postprocess.verify()
    args.output.mkdir(parents=True, exist_ok=False)
    cases = []
    for item in args.case:
        name, source = item.split("=", 1)
        folder = args.output / name
        (folder / "input").mkdir(parents=True)
        for path in (Path(source) / "classification.tsv", Path(source) / "reads.jsonl",
                     args.taxonomy / "nodes.dmp", args.taxonomy / "names.dmp"):
            shutil.copy2(path, folder / "input" / path.name)
        copy = folder / "input"
        cases.append(check_case(name, folder, copy / "classification.tsv", copy / "reads.jsonl",
                                copy / "nodes.dmp", copy / "names.dmp", postprocess))
    folder = args.output / "random-synthetic-seed20261019"
    nodes_list, rows = random_case(folder)
    nodes, names = write_taxonomy(folder / "taxonomy", nodes_list)
    classification, metadata = write_results(folder, rows)
    cases.append(check_case("random-synthetic-seed20261019", folder, classification, metadata, nodes, names, postprocess))
    summary = {"schema_version": 1, "check": "metapool-kaiju-outputs-with-real-helpers-and-krona",
               "helpers": postprocess.helpers.identity(), "krona": postprocess.krona.identity(),
               "cases": cases, "passed": all(case["passed"] for case in cases)}
    (args.output / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({case["case"]: [case["objects"], case["paired"], case["krona_total"], case["differences"][:3]]
                      for case in cases}, ensure_ascii=False), "passed=" + str(summary["passed"]))


if __name__ == "__main__":
    main()
