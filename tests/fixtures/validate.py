"""Check fixture provenance and selected hand-calculated exact matches.

The independent exhaustive exact matcher below models neither SEG nor Kaiju's
search shortcuts; it is an input sanity check, never an equivalence test.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path


def read_fasta(path: Path) -> list[tuple[str, str]]:
    records = []
    name = None
    sequence = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith(">"):
            if name is not None:
                records.append((name, "".join(sequence)))
            name, sequence = line[1:].split()[0], []
        else:
            sequence.append(line.strip())
    if name is not None:
        records.append((name, "".join(sequence)))
    return records


def fragments(dna: str) -> list[str]:
    # Standard genetic code in T,C,A,G codon order, independent of generator's
    # one-codon-per-amino-acid reverse translation.
    bases = "TCAG"
    amino = ("FFLLSSSSYY**CC*W" "LLLLPPPPHHQQRRRR"
             "IIIMTTTTNNKKSSRR" "VVVVAAAADDEEGGGG")
    codons = [a + b + c for a in bases for b in bases for c in bases]
    code = dict(zip(codons, amino))
    reverse = dna.translate(str.maketrans("ACGTN", "TGCAN"))[::-1]
    result = []
    for strand in (dna, reverse):
        for offset in range(3):
            protein = "".join(code.get(strand[i:i + 3], "*")
                              for i in range(offset, len(strand) - 2, 3))
            result.extend(part for part in protein.split("*") if len(part) >= 11)
    return result


def lca(ids: set[int], parents: dict[int, int]) -> int:
    chains = []
    for taxid in ids:
        chain = [taxid]
        while chain[-1] != 1:
            chain.append(parents[chain[-1]])
        chains.append(chain)
    for node in chains[0]:
        if all(node in chain for chain in chains[1:]):
            return node
    raise AssertionError("No LCA")


def validate(root: Path) -> dict:
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    for name, info in manifest["files"].items():
        data = (root / name).read_bytes()
        assert len(data) == info["bytes"], name
        assert hashlib.sha256(data).hexdigest() == info["sha256"], name
    mono = read_fasta(root / manifest["monolithic"])
    expected_records = [(r["id"], r["sequence"]) for r in manifest["reference_records"]]
    assert mono == expected_records
    for name, parts in manifest["partition_sets"].items():
        concatenated = []
        for part in parts:
            records = read_fasta(root / part["file"])
            assert [r[0] for r in records] == part["record_ids"], name
            concatenated.extend(records)
        assert Counter(concatenated) == Counter(mono), name

    single = dict(read_fasta(root / "reads.fna"))
    pairs1 = {name.removesuffix("/1"): seq for name, seq in read_fasta(root / "pairs_1.fna")}
    pairs2 = {name.removesuffix("/2"): seq for name, seq in read_fasta(root / "pairs_2.fna")}
    assert list(pairs1) == list(pairs2)
    assert len(single) == manifest["inputs"]["single"]["count"]
    assert len(pairs1) == manifest["inputs"]["paired"]["count"]
    parents = {int(row.split("|")[0]): int(row.split("|")[1])
               for row in (root / "nodes.dmp").read_text().splitlines()}
    by_kmer = defaultdict(list)
    for record in manifest["reference_records"]:
        seq = record["sequence"]
        for i in range(len(seq) - 10):
            by_kmer[seq[i:i + 11]].append((seq, i, record["taxid"]))

    def exact_result(dnas: list[str]) -> tuple[str, int, int | None]:
        best = 0
        ids = set()
        for dna in dnas:
            for fragment in fragments(dna):
                for offset in range(len(fragment) - 10):
                    for reference, position, taxid in by_kmer.get(fragment[offset:offset + 11], ()):
                        size = 11
                        while offset + size < len(fragment) and position + size < len(reference):
                            if fragment[offset + size] != reference[position + size]:
                                break
                            size += 1
                        if size > best:
                            best, ids = size, {taxid}
                        elif size == best:
                            ids.add(taxid)
        return ("C", lca(ids, parents), best) if best else ("U", 0, None)

    checked = 0
    for case in json.loads((root / "expected_mem.json").read_text())["cases"]:
        if case["label"] == "seg_low_complexity":
            continue  # The oracle deliberately does not implement NCBI SEG.
        dnas = [single[case["id"]]] if case["input"] == "single" else [pairs1[case["id"]], pairs2[case["id"]]]
        actual = exact_result(dnas)
        expected = (case["status"], case["taxid"], case["metric"])
        assert actual == expected, (case["label"], actual, expected)
        checked += 1
    return {"provenance_files_checked": len(manifest["files"]),
            "partition_sets_checked": len(manifest["partition_sets"]),
            "manual_mem_cases_sanity_checked": checked,
            "kaiju_executed": False, "SEG_modeled": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", nargs="?", type=Path, default=Path(__file__).parent / "tiny")
    args = parser.parse_args()
    print(json.dumps(validate(args.root), indent=2))
