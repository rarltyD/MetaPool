# An artificial Kaiju 1.10.3 data set

`generate.py` uses only the Python standard library and the fixed seed `20261005`. It writes 66 whole protein
records (1,498 amino acids), 27 DNA reads and 10 pairs; no NCBI database is downloaded. To reproduce:

```text
python tests/fixtures/generate.py
python tests/fixtures/validate.py
```

The first script does not run Kaiju. The second checks the checksums, that the exact multiset of records is
kept, and individual hand-picked MEM cases by an independent full search of exact substrings. It does not model
SEG or Kaiju's heuristics and is not a check of monolith/parts equivalence. The actual runs and their results are
described in `docs/equivalence_report.md`.

`tiny/mono.faa` holds every record. `tiny/partitions/two/` and `tiny/partitions/three/` distribute them by
ordinal; in `tiny/partitions/three_alt/` the last index holds the taxid 200 branch. Proteins are not cut,
repeated sequences are not removed. `manifest.json` pins every protein, taxid, length, ordinal and SHA-256, the
contents of each part, the SHA-256 of every file and of the generator, and the pinned upstream commit
`a36cd21d1c04d17a4f7e3744c17e8e8508e69e3b` (tag `v1.10.3`).

| Cases | Purpose |
|---|---|
| unique, reverse_complement | A full 40 aa match in a single taxid; both DNA strands |
| mem_length_10/11/12, short_input | The boundary of the default `-m 11`, a short input |
| stop_split, ambiguous_split | A stop codon and N split the translation into fragments of 12 and 14 aa |
| all_ambiguous_no_hit | No protein fragment |
| sibling_taxon_tie, cross_branch_tie | Ties within a branch (LCA 100) and across branches (LCA 1) |
| same_taxon_reference_multiplicity | Two identical records of one taxid are kept in the index |
| many_taxa_25_internal_lca_limit | 24 identical proteins of different taxids of branch 100 plus one taxid 210; reveals the internal LCA limit |
| seg_low_complexity | A poly-A protein, the default SEG on |
| greedy_score_64/65/66 | Different high-complexity 12-aa proteins with an exact diagonal BLOSUM62 score around the default `-s 65` |
| greedy_1/2/3_conservative_substitutions | One, two and three conservative substitutions in a 45-aa query |
| mem_start1_equal_prefix_shadow | A 30 aa query, suffix-29 in taxid 110 and prefix-29 in taxid 210: the stop of `greedyExact` at `i <= 1` can hide the tie |
| greedy_seed_shadowing | A 40 aa query; suffix-14 in taxid 110 hides suffix-7 in a variant of taxid 210, where the only substitution I→V precedes the seed |
| greedy_more_than20_equal_si | 24 different 15 aa fragments, each with score 85; checks Greedy's limit on the number of equal SIs |
| greedy_evalue_global_reject_local_accept | The query is padded with N to 165,678 nt: at score 65 the whole index's E-value ≈ 0.012, while the part holding the match gives less than 0.01 |
| pair_equal_conflict, pair_longer_side_wins | Equal or different maximal lengths of a pair's sides |
| pair_one_short, pair_both_short, pair_no_hit | Short sides and no match |
| pair_same_taxon, pair_tied_reference | Both sides support one taxid or tied taxa |
| duplicate_source_a/b, pair_duplicate_a/b | Different input objects with a repeated original name |
| pair_mismatch_query_length | A matching side and a long ambiguous side; E-value uses the sum of the lengths |

Every control profile must keep the default SEG and the chosen thresholds. For E-value the input was lengthened;
Kaiju's settings did not change. A long run of N gives no extra match and counts in `query_len` as
`ConsumerThread::doWork()` does.

`reads.fna` and `pairs_1/2.fna` carry safe unique ordinal names `MP_S_...` and `MP_P_...`; Kaiju normalises the
pair suffixes `/1` and `/2` the same way. `reads_source.fna` and `pairs_source_1/2.fna` keep repeated names for a
separate check of the input adapter. `objects.json` links each canonical ID to its ordinal, original name and case
name. Repeated original names must never be merged when comparing or restoring the user's output.

`expected_mem.json` holds 25 simple hand-made expectations for MEM, `-m 11`, SEG on. Cases of known upstream
limits have no invented «successful» expected answer here: plain Kaiju's result must be measured and compared with
the parts. All taxa are artificial; for example, taxid 110 in this set is not a real NCBI taxon.
