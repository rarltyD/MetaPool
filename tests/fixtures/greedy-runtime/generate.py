"""Extend the immutable tiny fixture with ordinal and Greedy boundary cases.

This produces synthetic test data only. It does not predict Kaiju results, alter
filters, download references or certify the partition algorithm.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import random


CODONS = dict(zip("ACDEFGHIKLMNPQRSTVWY", (
    "GCT", "TGT", "GAT", "GAA", "TTT", "GGT", "CAT", "ATT", "AAA", "CTG",
    "ATG", "AAT", "CCT", "CAA", "CGT", "TCT", "ACT", "GTT", "TGG", "TAT")))


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def encode(sequence: str) -> str:
    return "".join(CODONS[aa] for aa in sequence)


def fasta(records: list[tuple[str, str]]) -> bytes:
    return "".join(f">{header}\n{sequence}\n" for header, sequence in records).encode("ascii")


def generate(output: Path, source: Path | None = None) -> dict:
    source = source or Path(__file__).resolve().parents[1] / "tiny"
    original = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    for name, pin in original["files"].items():
        if sha256(source / name) != pin["sha256"]:
            raise ValueError("The preserved tiny fixture changed: " + name)
    if output.exists():
        raise FileExistsError("Refusing to replace an existing generated fixture")
    output.mkdir(parents=True)
    rng = random.Random(20261008)
    extra_proteins, singles, pairs, labels = [], [], [], []

    def balanced(length: int) -> str:
        result = ""
        while len(result) < length:
            block = list(CODONS)
            rng.shuffle(block)
            result += "".join(block)
        return result[:length]

    def add_read(label: str, sequence: str, header: str | None = None) -> None:
        singles.append((header or label, sequence))
        labels.append({"input": "extra_single", "ordinal": len(singles), "label": label})

    # Three records share the same prepared identifier. Two also share the
    # complete sequence, while a third is different. The ledger must retain all.
    first, second = balanced(39), balanced(41)
    extra_proteins += [("DUPLICATE_110", first), ("DUPLICATE_110", second),
                       ("DUPLICATE_110", first)]
    add_read("duplicate_protein_identical", encode(first), "duplicate source/1 first")
    add_read("duplicate_protein_different", encode(second), "duplicate source/1 second")
    add_read("duplicate_read_reverse", encode(first).translate(str.maketrans("ACGT", "TGCA"))[::-1],
             "duplicate source/1 third")

    # Upstream collects 21 distinct taxids because its comparison is >20. In
    # otherwise identical suffix intervals the 21st versus 22nd taxid therefore
    # matters. These groups use equal protein lengths and distinct query strings.
    for label, branch_a_count in (("taxid_outlier_21st", 20), ("taxid_outlier_22nd", 21)):
        sequence = balanced(36)
        for index in range(branch_a_count):
            extra_proteins.append((f"{label}_{index}_" + str(130 + index), sequence))
        extra_proteins.append((label + "_outlier_210", sequence))
        add_read(label, encode(sequence))

    # A repeated token cannot serve as a provenance key for suffixes shared by
    # records. It must not affect collection of the following distinct taxids.
    shared = balanced(37)
    extra_proteins += [("SHARED_DUPLICATE_130", shared), ("SHARED_DUPLICATE_130", shared)]
    extra_proteins += [(f"shared_limit_{taxid}", shared) for taxid in range(131, 151)]
    extra_proteins.append(("shared_limit_outlier_210", shared))
    add_read("duplicate_suffix_taxid_limit", encode(shared))

    # Parent priorities exceed the individual SEG pieces. Native preparation
    # must preserve the parent queue and apply these masks lazily during search.
    left, right = balanced(25), balanced(25)
    extra_proteins += [("SEG_LEFT_110", left), ("SEG_RIGHT_210", right)]
    add_read("lazy_seg_parent", encode(left + "A" * 28 + right))
    changed = left[:9] + ("V" if left[9] != "V" else "I") + left[10:]
    add_read("lazy_seg_parent_with_mismatch", encode(changed + "A" * 28 + right))
    add_read("seed6_without_extension", encode(left[:6]) + "N" * 60)
    add_read("seed7_without_extension", encode(left[:7]) + "N" * 60)
    extra_proteins += [("SHORT_HIGH_10_110", "WCWHWYCHWM"),
                       ("SHORT_HIGH_11_210", "WCWHWYCHWMI")]
    add_read("length10_high_score", encode("WCWHWYCHWM") + "N" * 20)
    add_read("length11_high_score", encode("WCWHWYCHWMI") + "N" * 20)
    add_read("zero_translatable", "N" * 90)
    add_read("short_two_nt", "AC")
    add_read("lowercase_input", encode(first).lower())

    pairs += [("duplicate/1 first", encode(first), "N" * 15),
              ("duplicate/1 second", "N" * 15, encode(second)),
              ("cross_branch", encode(left), encode(right)),
              ("lazy_seg_pair", encode(left + "A" * 28 + right), "N" * 15),
              ("both_short", "AC", "AC"),
              ("both_ambiguous", "N" * 91, "N" * 92)]

    written = {}

    def write(name: str, data: bytes) -> None:
        path = output / name
        path.write_bytes(data)
        written[name] = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    write("mono.faa", (source / "mono.faa").read_bytes() + fasta(extra_proteins))
    write("nodes.dmp", (source / "nodes.dmp").read_bytes())
    write("names.dmp", (source / "names.dmp").read_bytes())
    for name in ("reads_source.fna", "pairs_source_1.fna", "pairs_source_2.fna"):
        write(name, (source / name).read_bytes())
    write("extra_reads.fna", fasta(singles))
    for mate in (1, 2):
        write(f"extra_pairs_{mate}.fna", fasta([(name.split("/", 1)[0] + f"/{mate} " + name,
                                                 r1 if mate == 1 else r2) for name, r1, r2 in pairs]))

    # This separate boundary input has exactly one diverse score-65 target.
    # Actual thresholds are obtained from the native C++ V operation by the
    # runtime harness; Python math here only chooses a useful input size.
    score65 = next(record["sequence"] for record in original["reference_records"]
                   if record["label"] == "greedy_score_65")
    residues = original["protein_residues"] + sum(len(seq) for _, seq in extra_proteins)
    bitscore = (0.3176 * 65 - (-2.009915479)) / 0.6931471805
    query_aa = math.ceil(0.012 * 2 ** bitscore / residues)
    boundary = encode(score65) + "N" * (query_aa * 3 - len(score65) * 3)
    write("boundary_single.fna", fasta([("Evalue_boundary", boundary)]))
    # Each mate is 1 nucleotide past a multiple of 3. Kaiju divides the two
    # lengths separately before adding. This can differ from sum(lengths)/3.
    paired_total = len(boundary) + 2
    first_length = next(length for length in range(len(score65) * 3 + 1, paired_total // 2, 3)
                        if length / 3.0 + (paired_total - length) / 3.0 != paired_total / 3.0)
    other_length = paired_total - first_length
    mate1 = encode(score65) + "N" * (first_length - len(score65) * 3)
    mate2 = "N" * other_length
    write("boundary_pairs_1.fna", fasta([("Evalue_pair/1", mate1)]))
    write("boundary_pairs_2.fna", fasta([("Evalue_pair/2", mate2)]))
    manifest = {
        "schema_version": 1, "synthetic_only": True,
        "description": "Additional Greedy/ordinal adversaries; expected classifications come from pinned upstream controls",
        "generator_sha256": sha256(Path(__file__)),
        "tiny_manifest_sha256": sha256(source / "manifest.json"),
        "source_files": {name: pin["sha256"] for name, pin in original["files"].items()},
        "record_count": original["record_count"] + len(extra_proteins), "protein_residues": residues,
        "extra_protein_records": len(extra_proteins), "duplicate_protein_header": "DUPLICATE_110",
        "inputs": {
            "tiny_single": {"file1": "reads_source.fna", "count": original["inputs"]["single"]["count"]},
            "tiny_paired": {"file1": "pairs_source_1.fna", "file2": "pairs_source_2.fna", "count": original["inputs"]["paired"]["count"]},
            "extra_single": {"file1": "extra_reads.fna", "count": len(singles)},
            "extra_paired": {"file1": "extra_pairs_1.fna", "file2": "extra_pairs_2.fna", "count": len(pairs)},
            "boundary_single": {"file1": "boundary_single.fna", "count": 1},
            "boundary_paired": {"file1": "boundary_pairs_1.fna", "file2": "boundary_pairs_2.fna", "count": 1}},
        "adversaries": labels, "boundary": {"target_score": 65, "single_query_length": query_aa,
            "paired_lengths_nt": [len(mate1), len(mate2)],
            "paired_query_length": len(mate1) / 3.0 + len(mate2) / 3.0}, "files": written}
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--output", type=Path, required=True)
    cli.add_argument("--source", type=Path)
    args = cli.parse_args()
    result = generate(args.output, args.source)
    print(json.dumps({key: result[key] for key in ("record_count", "protein_residues", "extra_protein_records")}, indent=2))
