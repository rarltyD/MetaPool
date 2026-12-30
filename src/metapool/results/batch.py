"""Split a finished batch (several samples searched together) into samples.

The batch was searched as one canonical stream: ordinals are continuous and
``reads.jsonl`` records the 1-based ``sample`` of every object. Kaiju decides
each read or pair on its own, so a sample's answers are those of a separate
analysis of that sample. This module only routes the already verified lines:

    results/samples/NN/   classification.tsv, reads.jsonl (ordinals 1..n of the
                          sample; ids keep the batch numbering), report/, kaiju/
    results/batch/        samples.tsv, compare_<level>.tsv (taxon × sample),
                          README.txt, and with Kaiju helpers summary_<rank>.tsv
                          (kaiju2table over all samples) and krona.html
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
import sqlite3
from typing import Callable

from metapool.results.ranks import SUMMARY_RANKS
from metapool.results.report import build_report

README = """MetaPool — sample batch
=======================

samples.tsv               Folder of each sample (samples/NN), its name and number of objects.
compare_final.tsv         Assigned taxa × samples: reads/pairs and share of all objects of each sample.
compare_<rank>.tsv        The same at a rank (phylum … species; counts include descendants, as in kaiju2table).
summary_<rank>.tsv        kaiju2table over all samples at once (if the runtime has the Kaiju helper programs).
krona.html                Krona with all samples; choose a sample in the list at the top left.

Each sample is a separate analysis: the database parts were searched once for the
whole batch, but the answer for a read or pair never depends on other samples.
The full result of each sample is in samples/NN/.
"""


def folder_name(sample: int) -> str:
    return f"{sample:02d}"


def split_classification(classification: Path, metadata: Path, samples_root: Path, sample_objects: list[int],
                         check: Callable[[], None]) -> None:
    ends, total = [], 0
    for count in sample_objects:
        total += count
        ends.append(total)
    starts = [end - count for end, count in zip(ends, sample_objects)]
    folders = [samples_root / folder_name(number) for number in range(1, len(sample_objects) + 1)]
    for folder in folders:
        folder.mkdir(parents=True)
    handles = [(folder / "classification.tsv").open("w", encoding="utf-8", newline="\n") for folder in folders]
    try:
        with classification.open(encoding="utf-8") as stream:
            for number, line in enumerate(stream, 1):
                if number % 4096 == 0:
                    check()
                object_id = line.split("\t", 2)[1]
                ordinal = int(object_id[2:])
                sample = next((index for index, end in enumerate(ends) if ordinal <= end), None)
                if sample is None or ordinal < 1:
                    raise ValueError("Object id outside every sample range: " + object_id)
                handles[sample].write(line)
    finally:
        for handle in handles:
            handle.close()
    handles = [(folder / "reads.jsonl").open("w", encoding="utf-8", newline="\n") for folder in folders]
    try:
        with metadata.open(encoding="utf-8") as stream:
            for line in stream:
                row = json.loads(line)
                sample = row.pop("sample") - 1
                if not starts[sample] < row["ordinal"] <= ends[sample]:
                    raise ValueError("Batch metadata sample does not match its ordinal range")
                row["batch_ordinal"] = row["ordinal"]
                row["ordinal"] -= starts[sample]
                handles[sample].write(json.dumps(row, ensure_ascii=False) + "\n")
    finally:
        for handle in handles:
            handle.close()


def write_compare_tables(destination: Path, samples_root: Path, labels: list[str], objects: list[int],
                         ranked: bool) -> None:
    levels = ["final", *(SUMMARY_RANKS if ranked else ())]
    for level in levels:
        rows: dict[int, dict] = {}
        for index, label in enumerate(labels):
            db = sqlite3.connect(samples_root / folder_name(index + 1) / "report" / "results.sqlite")
            try:
                if level == "final":
                    query = ("SELECT taxid, objects, name, path FROM taxa_detail" if ranked
                             else "SELECT taxid, count, name, '' FROM taxa")
                    data = db.execute(query)
                else:
                    data = db.execute("SELECT s.taxid, s.objects, l.name, l.path FROM rank_summary s "
                                      "JOIN lineage l USING(taxid) WHERE s.rank=? AND s.kind='taxon'", (level,))
                for taxid, count, name, path in data:
                    entry = rows.setdefault(taxid, {"name": name, "path": path, "counts": [0] * len(labels)})
                    entry["counts"][index] = count
            finally:
                db.close()
        ordered = sorted(rows.items(), key=lambda item: (-sum(item[1]["counts"]), item[0]))
        with (destination / f"compare_{level}.tsv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, delimiter="\t")
            writer.writerow(["taxid", "scientific_name", "taxon_path", *labels,
                             *(f"{label} %" for label in labels)])
            for taxid, entry in ordered:
                writer.writerow([taxid, entry["name"], entry["path"], *entry["counts"],
                                 *(f"{100.0 * count / total:.6f}" for count, total in zip(entry["counts"], objects))])


def sample_tables(results: Path, number: int, label: str, count: int, *, profile_mode: str, paired: bool,
                  names: Path | None, nodes: Path | None, provenance: dict, execution_mode: str, postprocess=None,
                  taxonomy_cache: Path | None = None, at_once: int = 1,
                  check_cancelled: Callable[[], None] | None = None) -> dict:
    """What sample `number` of a batch that is split is given: its report and Kaiju's files. Returns its line of the
    batch's index. It reads and writes only that sample's folder. at_once: Kaiju's programs at a time."""
    folder = results / "samples" / folder_name(number)
    report = build_report(folder / "classification.tsv", folder / "reads.jsonl", folder / "report",
                          profile_mode=profile_mode, paired=paired, names=names, nodes=nodes,
                          provenance=dict(provenance, batch_sample={"number": number, "label": label}),
                          experimental=(execution_mode or "monolithic") != "monolithic",   # as the manifest reckons it
                          execution_mode=execution_mode, taxonomy_cache=taxonomy_cache, check_cancelled=check_cancelled)
    summary = json.loads((report / "summary.json").read_text(encoding="utf-8"))
    if summary["objects"] != count:
        raise ValueError(f"Sample {label}: report counts {summary['objects']} objects, expected {count}")
    if postprocess is not None and names is not None and nodes is not None:
        from metapool.results.kaiju_outputs import build_kaiju_outputs
        build_kaiju_outputs(folder / "kaiju", report=report, classification=folder / "classification.tsv",
                            metadata=folder / "reads.jsonl", nodes=nodes, names=names, postprocess=postprocess,
                            label=label, at_once=at_once, check_cancelled=check_cancelled)
    return {"number": number, "folder": "samples/" + folder_name(number), "label": label, "objects": count,
            "classified": summary["classified"]}


def split_batch(results: Path, *, sample_objects: list[int], labels: list[str], profile_mode: str, paired: bool,
                names: Path | None, nodes: Path | None, provenance: dict, execution_mode: str,
                postprocess=None, taxonomy_cache: Path | None = None, at_once: int = 1,
                tables: Callable[[], list[dict]] | None = None,
                check_cancelled: Callable[[], None] | None = None) -> dict:
    """tables: makes `sample_tables` of every sample, once the batch is split, and returns their lines in order (the
    job does several at a time, runtime/final_tables.py); without it they are made here, one after another."""
    check = check_cancelled or (lambda: None)
    if len(labels) != len(sample_objects) or len(labels) < 2:
        raise ValueError("A batch needs a label and an object count for every sample")
    samples_root = results / "samples"
    split_classification(results / "classification.tsv", results / "reads.jsonl", samples_root, sample_objects, check)
    index = tables() if tables is not None else [
        sample_tables(results, number, label, count, profile_mode=profile_mode, paired=paired, names=names, nodes=nodes,
                      provenance=provenance, execution_mode=execution_mode, postprocess=postprocess,
                      taxonomy_cache=taxonomy_cache, at_once=at_once, check_cancelled=check)
        for number, (label, count) in enumerate(zip(labels, sample_objects), 1)]
    destination = results / "batch"
    destination.mkdir()
    ranked = nodes is not None
    write_compare_tables(destination, samples_root, labels, sample_objects, ranked)
    with (destination / "samples.tsv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, delimiter="\t")
        writer.writerow(["folder", "sample", "objects", "classified"])
        for entry in index:
            writer.writerow([entry["folder"], entry["label"], entry["objects"], entry["classified"]])
    (destination / "README.txt").write_text(README, encoding="utf-8", newline="\n")
    if postprocess is not None and names is not None and nodes is not None:
        from metapool.results.kaiju_outputs import build_batch_outputs
        build_batch_outputs(destination, samples_root=samples_root,
                            samples=[(folder_name(entry["number"]), entry["label"]) for entry in index],
                            nodes=nodes, names=names, postprocess=postprocess, at_once=at_once, check_cancelled=check)
    batch = {"schema_version": 1, "samples": index, "objects": sum(sample_objects)}
    (destination / "samples.json").write_text(json.dumps(batch, indent=2, ensure_ascii=False) + "\n",
                                              encoding="utf-8", newline="\n")
    return batch
