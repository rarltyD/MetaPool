"""Generate a synthetic Kaiju fixture without downloading biological databases.

Only the Python standard library is used. Records, their multiplicity and taxids
are preserved exactly across partition sets. This script does not run Kaiju.
"""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import random


CODONS = dict(zip("ACDEFGHIKLMNPQRSTVWY", [
    "GCT", "TGT", "GAT", "GAA", "TTT", "GGT", "CAT", "ATT", "AAA",
    "CTG", "ATG", "AAT", "CCT", "CAA", "CGT", "TCT", "ACT", "GTT",
    "TGG", "TAT",
]))
DIAG = dict(zip("ACDEFGHIKLMNPQRSTVWY", [4, 9, 6, 5, 6, 6, 8, 4, 5, 4,
                                           5, 6, 7, 5, 5, 4, 5, 4, 11, 7]))
SEED = 20261005


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def encode(protein: str) -> str:
    return "".join(CODONS[aa] for aa in protein)


def revcomp(dna: str) -> str:
    return dna.translate(str.maketrans("ACGTN", "TGCAN"))[::-1]


def fasta(records: list[tuple[str, str]]) -> str:
    # Kaiju's FASTA reader supports multiline sequence records.
    return "".join(">" + name + "\n" + "\n".join(seq[i:i + 80]
                   for i in range(0, len(seq), 80)) + "\n"
                   for name, seq in records)


def generate(output: Path) -> dict:
    rng = random.Random(SEED)
    alphabet = list(CODONS)
    reference = []
    singles = []
    pairs = []
    expected = []

    def balanced(length: int) -> str:
        result = ""
        while len(result) < length:
            block = alphabet.copy()
            rng.shuffle(block)
            result += "".join(block)
        return result[:length]

    def score_sequence(score: int, length: int = 12) -> str:
        for _ in range(100000):
            seq = "".join(rng.sample(alphabet, length))
            if sum(DIAG[aa] for aa in seq) == score:
                return seq
        raise RuntimeError("Could not find diverse exact score fixture")

    def ref(label: str, taxid: int, sequence: str) -> None:
        ordinal = len(reference) + 1
        reference.append({"ordinal": ordinal, "id": f"MP_REF_{ordinal:05d}_{taxid}",
                          "label": label, "taxid": taxid, "sequence": sequence,
                          "length": len(sequence), "sequence_sha256": digest(sequence.encode())})

    def single(label: str, dna: str, source_name: str | None = None,
               manual: tuple[str, int, int | None] | None = None) -> str:
        name = f"MP_S_{len(singles) + 1:08d}"
        singles.append({"id": name, "ordinal": len(singles) + 1,
                        "label": label, "source_name": source_name or label,
                        "dna": dna, "length_nt": len(dna)})
        if manual:
            expected.append({"input": "single", "id": name, "label": label,
                             "status": manual[0], "taxid": manual[1], "metric": manual[2]})
        return name

    def pair(label: str, dna1: str, dna2: str, source_name: str | None = None,
             manual: tuple[str, int, int | None] | None = None) -> str:
        name = f"MP_P_{len(pairs) + 1:08d}"
        pairs.append({"id": name, "ordinal": len(pairs) + 1, "label": label,
                      "source_name": source_name or label, "dna1": dna1, "dna2": dna2,
                      "length1_nt": len(dna1), "length2_nt": len(dna2)})
        if manual:
            expected.append({"input": "paired", "id": name, "label": label,
                             "status": manual[0], "taxid": manual[1], "metric": manual[2]})
        return name

    a, b = balanced(40), balanced(40)
    ref("unique_a", 110, a)
    ref("unique_b", 210, b)
    single("unique_a_full", encode(a), manual=("C", 110, 40))
    single("unique_b_full_last_part", encode(b), manual=("C", 210, 40))
    single("reverse_complement", revcomp(encode(a)), manual=("C", 110, 40))
    for n in (10, 11, 12):
        single(f"mem_length_{n}", encode(a[:n]),
               manual=("U", 0, None) if n < 11 else ("C", 110, n))
    single("short_input_2nt", "AC", manual=("U", 0, None))
    single("all_ambiguous_no_hit", "N" * 120, manual=("U", 0, None))
    single("stop_split", encode(a[:12]) + "TAA" + encode(a[20:34]),
           manual=("C", 110, 14))
    single("ambiguous_split", encode(a[:12]) + "NNN" + encode(a[20:34]),
           manual=("C", 110, 14))
    single("duplicate_source_a", encode(a), "duplicate/1 same source name", ("C", 110, 40))
    single("duplicate_source_b", encode(b), "duplicate/1 same source name", ("C", 210, 40))

    sibling, cross, same = balanced(24), balanced(25), balanced(26)
    ref("sibling_tie_a", 110, sibling)
    ref("sibling_tie_b", 111, sibling)
    single("sibling_taxon_tie", encode(sibling), manual=("C", 100, 24))
    ref("cross_branch_tie_a", 112, cross)
    ref("cross_branch_tie_b", 210, cross)
    single("cross_branch_tie", encode(cross), manual=("C", 1, 25))
    ref("same_taxon_duplicate_1", 110, same)
    ref("same_taxon_duplicate_2", 110, same)
    single("same_taxon_reference_multiplicity", encode(same), manual=("C", 110, 26))

    many = balanced(27)
    for i in range(24):
        ref(f"many_taxa_branch_a_{i}", 130 + i, many)
    ref("many_taxa_branch_b_outlier", 210, many)
    single("many_taxa_25_internal_lca_limit", encode(many))
    ref("seg_poly_a", 110, "A" * 40)
    single("seg_low_complexity", encode("A" * 40), manual=("U", 0, None))

    score_seqs = {score: score_sequence(score) for score in (64, 65, 66)}
    for score, seq in score_seqs.items():
        ref(f"greedy_score_{score}", 120, seq)
        single(f"greedy_score_{score}", encode(seq))

    mismatch_ref = balanced(45)
    ref("greedy_mismatch_reference", 111, mismatch_ref)
    conservative = {"A": "S", "C": "A", "D": "E", "E": "D", "F": "Y",
                    "G": "S", "H": "Y", "I": "V", "K": "R", "L": "I",
                    "M": "L", "N": "D", "P": "T", "Q": "E", "R": "K",
                    "S": "T", "T": "S", "V": "I", "W": "Y", "Y": "F"}
    for n in (1, 2, 3):
        query = list(mismatch_ref)
        for pos in (9, 23, 35)[:n]:
            query[pos] = conservative[query[pos]]
        single(f"greedy_{n}_conservative_substitutions", encode("".join(query)))

    mem_shadow = balanced(30)
    ref("mem_shadow_suffix_29", 110, mem_shadow[1:])
    ref("mem_shadow_prefix_29", 210, mem_shadow[:-1])
    single("mem_start1_equal_prefix_shadow", encode(mem_shadow))

    greedy_shadow = list(balanced(40))
    greedy_shadow[32] = "I"
    greedy_shadow = "".join(greedy_shadow)
    greedy_b = greedy_shadow[:32] + "V" + greedy_shadow[33:]
    ref("greedy_shadow_suffix_14", 110, greedy_shadow[26:])
    ref("greedy_shadow_mismatch_before_suffix_7", 210, greedy_b)
    single("greedy_seed_shadowing", encode(greedy_shadow))

    fragments = []
    for i in range(24):
        seq = score_sequence(85, length=15)
        fragments.append(seq)
        ref(f"greedy_equal_si_{i}", 160 + i if i < 23 else 210, seq)
    single("greedy_more_than20_equal_si", "TAA".join(encode(seq) for seq in fragments))

    pair("pair_equal_conflict", encode(a[:24]), encode(b[:24]), manual=("C", 1, 24))
    pair("pair_longer_side_wins", encode(a[:25]), encode(b[:24]), manual=("C", 110, 25))
    pair("pair_one_short", encode(a[:10]), encode(b), manual=("C", 210, 40))
    pair("pair_both_short", encode(a[:10]), encode(b[:10]), manual=("U", 0, None))
    pair("pair_same_taxon", encode(a[:23]), revcomp(encode(a[:23])), manual=("C", 110, 23))
    pair("pair_no_hit", "N" * 90, "N" * 90, manual=("U", 0, None))
    pair("pair_tied_reference", encode(sibling), encode(sibling), manual=("C", 100, 24))
    pair("pair_duplicate_a", encode(a), "N" * 90, "duplicate", ("C", 110, 40))
    pair("pair_duplicate_b", encode(b), "N" * 90, "duplicate", ("C", 210, 40))
    pair("pair_mismatch_query_length", encode(mismatch_ref), "N" * 2000)

    # Same default -E 0.01, same input and same protein composition. Ns increase
    # query_len without creating a longer translated matching fragment. The
    # target .012 is deliberately above .01, while its containing shard is
    # smaller and normally passes .01. This detects local database-size bias.
    db_length = sum(record["length"] for record in reference)
    bitscore = (0.3176 * 65 - (-2.009915479)) / 0.6931471805
    query_aa = math.ceil(0.012 * 2 ** bitscore / db_length)
    boundary_dna = encode(score_seqs[65]) + "N" * (query_aa * 3 - 36)
    boundary_id = single("greedy_evalue_global_reject_local_accept", boundary_dna)

    parents = {1: 1, 100: 1, 200: 1, 110: 100, 111: 100, 112: 100,
               120: 100, 210: 200, 211: 200}
    for taxid in list(range(130, 154)) + list(range(160, 184)):
        parents[taxid] = 100

    output.mkdir(parents=True, exist_ok=True)
    written = {}

    def write(path: str, text: str) -> None:
        destination = output / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        data = text.encode("utf-8")
        destination.write_bytes(data)
        written[path] = {"sha256": digest(data), "bytes": len(data)}

    def write_json(path: str, value: object) -> None:
        write(path, json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n")

    write("mono.faa", fasta([(r["id"], r["sequence"]) for r in reference]))
    write("nodes.dmp", "".join(f"{taxid}\t|\t{parent}\t|\t"
          f"{'no rank' if taxid == 1 else 'genus' if taxid in (100, 200) else 'species'}\t|\t\n"
          for taxid, parent in sorted(parents.items())))
    write("names.dmp", "".join(f"{taxid}\t|\tSynthetic taxon {taxid}\t|\t\t|\tscientific name\t|\t\n"
                               for taxid in sorted(parents)))
    write("reads.fna", fasta([(r["id"], r["dna"]) for r in singles]))
    write("reads_source.fna", fasta([(r["source_name"], r["dna"]) for r in singles]))
    for mate in (1, 2):
        write(f"pairs_{mate}.fna", fasta([(r["id"] + f"/{mate}", r[f"dna{mate}"]) for r in pairs]))
        write(f"pairs_source_{mate}.fna", fasta([(r["source_name"] + f"/{mate} synthetic pair", r[f"dna{mate}"]) for r in pairs]))

    sets = {}
    for set_name, count in (("two", 2), ("three", 3), ("three_alt", 3)):
        parts = [[] for _ in range(count)]
        for r in reference:
            if set_name == "three_alt":
                index = 2 if r["taxid"] >= 200 else 0 if r["taxid"] in (110, 111, 112) else 1
            else:
                index = (r["ordinal"] - 1) % count
            parts[index].append(r)
        combined = Counter(r["id"] for part in parts for r in part)
        assert combined == Counter(r["id"] for r in reference)
        sets[set_name] = []
        for i, records in enumerate(parts):
            path = f"partitions/{set_name}/part{i + 1}.faa"
            write(path, fasta([(r["id"], r["sequence"]) for r in records]))
            sets[set_name].append({"id": f"part{i + 1}", "file": path,
                                   "record_ids": [r["id"] for r in records],
                                   "record_count": len(records),
                                   "protein_residues": sum(r["length"] for r in records)})

    object_rows = [{k: v for k, v in r.items() if k not in ("dna", "dna1", "dna2")}
                   | {"input": "single"} for r in singles]
    object_rows += [{k: v for k, v in r.items() if k not in ("dna", "dna1", "dna2")}
                    | {"input": "paired"} for r in pairs]
    write_json("objects.json", object_rows)
    write_json("expected_mem.json", {
        "profile": {"mode": "mem", "min_fragment_length": 11, "SEG": True},
        "method": "Manually selected exact-match cases; expected values are not copied from Kaiju or reducer output.",
        "excluded_adversaries": ["mem_start1_equal_prefix_shadow", "many_taxa_25_internal_lca_limit",
                                  "greedy_seed_shadowing", "greedy_more_than20_equal_si"],
        "cases": expected,
    })
    manifest = {
        "schema_version": 1, "generator": "../generate.py", "seed": SEED,
        "generator_sha256": digest(Path(__file__).read_bytes()),
        "upstream": {"version": "1.10.3", "tag": "v1.10.3",
                     "commit": "a36cd21d1c04d17a4f7e3744c17e8e8508e69e3b"},
        "synthetic_only": True, "monolithic": "mono.faa", "taxonomy": "nodes.dmp",
        "reference_records": reference, "record_count": len(reference),
        "protein_residues": db_length, "partition_sets": sets,
        "inputs": {"single": {"file": "reads.fna", "source_file": "reads_source.fna", "count": len(singles)},
                   "paired": {"file1": "pairs_1.fna", "file2": "pairs_2.fna",
                              "source_file1": "pairs_source_1.fna", "source_file2": "pairs_source_2.fna", "count": len(pairs)}},
        "evalue_boundary": {"id": boundary_id, "query_len_aa": query_aa, "target_score": 65,
                            "global_expected_evalue_if_score65": db_length * query_aa * 2 ** (-bitscore),
                            "threshold": 0.01},
        "files": written,
    }
    write_json("manifest.json", manifest)
    return {"output": str(output), "reference_records": len(reference),
            "protein_residues": db_length, "single_reads": len(singles), "pairs": len(pairs),
            "evalue_boundary_query_nt": len(boundary_dna), "manual_mem_cases": len(expected)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path(__file__).parent / "tiny")
    args = parser.parse_args()
    print(json.dumps(generate(args.output), ensure_ascii=False, indent=2))
