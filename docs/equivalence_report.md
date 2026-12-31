# Equivalence with monolithic Kaiju: what was run and what it showed

MetaPool's contract: every read is searched in **all** database parts, and the result equals unchanged monolithic
Kaiju 1.10.3 (status, taxid, score or match length). MEM and Greedy are verified separately. This report collects
the experiments behind that claim, from the first negative result to the checks every release repeats. The code
reasons are in [kaiju_source_audit.md](kaiju_source_audit.md).

All numbers below are repeated comparisons of small synthetic inputs unless said otherwise, not independent
biological samples. No check here proves equivalence for any data, any profile or another Kaiju version.

## The reference

- Kaiju **1.10.3**, official tag `v1.10.3`, commit `a36cd21d1c04d17a4f7e3744c17e8e8508e69e3b`.
- The source archive `kaiju-1.10.3.zip`: SHA-256 `c3d5b2c366e7e16be2be8c0906ccc4fff30c9536d0abb08ce27fdff7911888bb`. All
  134 files match the official checkout (after CRLF/LF normalisation); the ledger is
  [`source-lock.json`](../source-lock.json). `vendor/` is never changed.
- The reference build is the unpatched upstream, built in WSL (Ubuntu 24.04). The patched builds run the same code
  when their extra options are absent; this ordinary branch is also compared with upstream.
- Profiles: `-a mem` or `-a greedy`, `-m 11`, `-s 65`, `-e 3`, `-E 0.01`, SEG **on** (`-x`), seed length 7 (the
  version's default), 1 or 2 threads; extra profiles below. No filter is switched off and no threshold is relaxed
  to obtain agreement.

## The test data

- tiny: 66 whole protein records (1,498 aa) with a synthetic taxonomy; 27 single DNA reads and 10 pairs
  (`tests/fixtures/`, [README](../tests/fixtures/README.md)). Partitions: 2 parts, 3 parts and an alternative
  3-part split. Record multisets, taxids, multiplicity and SHA-256 are checked; the `.fmi` files are never cut.
- greedy-runtime: 139 whole records (4,087 aa) with the tiny set plus adversarial cases: repeated protein and read
  IDs, ties across taxids, the limits of 20 SIs / 21 taxids, lazy SEG, pair arithmetic, E-value boundaries.
- medium: a larger synthetic database of 3 parts with 3,500 reads (`tests/runtime/compare_modes.sh`,
  `greedy_checks.sh`).
- Every object carries its own ordinal ID; repeated original names are kept apart and never merged.
- Every part order is run: 2 orders for two parts, 6 for each three-part scheme — 14 per combination of mode, input
  and thread count.

## 1. The first experiment: independent search per part does not work

5–7 October 2026. Every read was searched in every part with stock Kaiju, and the parts were merged by the
natural rule: the largest local length or score, on a tie the LCA of the local taxids. The matrix had 168
comparisons (MEM, Greedy, Greedy plus a global E-value re-filter); **84 had at least one difference**.

| Mode / merge | Single reads: differences per order | Pairs: differences per order |
|---|---:|---:|
| MEM: max length + LCA of local taxids | 3 / 27 | 0 / 10 |
| Greedy: max score + LCA, local E-value | 4 / 27 | 0 / 10 |
| Greedy: plus the whole-database E-value with the same threshold | 3 / 27 | 0 / 10 |

The counterexamples, as `(status, taxid, length or score)`:

| Case | Unchanged monolith | Parts + max/LCA | Reason |
|---|---|---|---|
| `MP_S_00000016`, MEM, 25 taxids | `(C,100,27)` | `(C,1,27)` | The internal taxid set is capped; different parts include different taxids. |
| `MP_S_00000024`, MEM, equal prefix/suffix | `(C,110,29)` | `(C,1,29)` | `greedyExact` stops when a suffix starts at position 1 and does not see the equal prefix of another taxon. |
| `MP_S_00000026`, MEM, many equal fragments | `(C,100,15)` | `(C,1,15)` | The cap on internal taxids, not only on printed accessions. |
| `MP_S_00000016`, Greedy | `(C,100,163)` | `(C,1,163)` | The taxid cap before the LCA. |
| `MP_S_00000025`, Greedy, hidden seed | `(C,210,186)` | `(C,210,231)` | A longer exact seed of another record in the whole index hides a short seed that allows a better Greedy extension in a single part. |
| `MP_S_00000026`, Greedy | `(C,100,85)` | `(C,1,85)` | The first 20 equal SIs and the taxid cap take part in the classification. |
| `MP_S_00000027`, Greedy, E-value boundary | `(U,0,0)` | `(C,120,65)` | The local index size gives E below 0.01; the whole size gives about 0.0120001. |

A `U` line does not print the best rejected score; the 0 above marks a missing value, not a score of 0 inside the
search. Isolated `-d` runs confirmed both traced cases (in the hidden-seed case: seed 14 in the monolith, seed 7 in
the part, then the substitution `I→V`, length 40, score 231; both E-values far below the threshold, so no E-value
context can remove it).

Two narrow repairs were tried and kept as negative results:

- **A global E-value** (an external re-filter, then an optional `-D` patch `global-db-length-v1`) removed case 27,
  but 14 of 28 comparisons still differed.
- **Another LCA in `kaiju-mergeOutputs`** (`merge-lca-v1`: the common ancestor of a taxon and one above it, whatever the order of
  the two files) did not remove the search differences. The tool is made for joining the results of two runs, not for the parts of
  one database.

Neither patch is used. Conclusion: a merge of final local
answers cannot be equivalent; the global decisions of the search itself have to be replayed over every part.

## 2. MEM over all parts

The first design, the MEM observer (October 2026), and then MEM v2 (`global-search-mem-lengths-v1` + `mpmem`) export
the facts each part knows — the match length at every query end, then the places of the final matches — and replay
`greedyExact`, the fragment loop and the global suffix order with the 21-taxid cap
([mem_v2_design.md](mem_v2_design.md)).

- Observer and replay, October: 168 tiny comparisons (3,108 objects), then 20 job comparisons in WSL (370 objects,
  every order of 2/3 parts, `-m 11/12/25`, 1/2 threads, SE/PE): **0 differences** in status, taxid, length.
- MEM v2 (23 October): tiny 3 parts and greedy-runtime (two, three, three_alt), SE/PE and the extra and boundary
  sets, every part order: **0 differences**. Pass 1 equals the observer's lines on 25 thousand ends.
- A real database: nr_euk 2023 in 47 parts, a real sample of 1,593,565 reads, against a monolithic Kaiju MEM run
  of the same sample: **0 differences in status or taxid**, 1,480,496 classified in both;
  the monolith's file had no length column, so lengths were not compared.

## 3. Greedy over all parts

The Greedy frontier (`global-search-greedy-frontier-v1`, October 2026; then `-v3` and later) lets one coordinator own the
single global fragment queue and the best score, while each part only answers index requests; a decision is made
only after every part has answered, an empty interval included ([greedy_frontier_v3.md](greedy_frontier_v3.md)).

The formal native series of 9 October (worker v5, every order actually run, no replayed answers):

| Series | Profiles and coverage | Comparisons | Objects compared | Differences |
|---|---|---:|---:|---:|
| Full matrix | e0/e1/e3; tiny SE/PE and adversarial inputs; all 14 orders | 168 | 2,436 | 0 |
| Extra profiles | s64/s66/m12/two threads; first order of each scheme | 48 | 696 | 0 |
| E-value boundaries | SE/PE, the default and the native exact value ±1 ULP; all 14 orders | 112 | 112 | 0 |
| **Total** | **status, taxid, score and the hidden best score before E-value** | **328** | **3,244** | **0** |

- For `U` the ordinary output has no score, so the hidden best score was taken from native upstream `-d` with the
  same filters, not from a Python formula.
- The native E-values of the two boundary inputs are `0.012000174775849855` and `0.012000569999469912`. In every
  order a cutoff 1 ULP below gave U, the exact value and 1 ULP above gave C. The pair input tells
  `len1/3 + len2/3` from `(len1+len2)/3` by one double ULP.
- Stop and resume of a Greedy job (33 objects) gave 0 differences and kept the finished first 32 unchanged.
- The C++ coordinator `mpgreedy` is checked against the Python reference `greedy_replay.py` on random
  cases (`tests/runtime/check_mpgreedy.sh`).

## 4. The checks every release repeats

Run inside WSL from `tests/runtime/`, which stays on the author's machines ([tests/README.md](../tests/README.md)).

| Check | What it compares |
|---|---|
| `greedy_checks.sh LABEL` | the Greedy matrix, profiles, E-value boundaries and the medium database against the monolith |
| `check_mpgreedy.sh --random 300` | C++ `mpgreedy` against Python `greedy_replay` |
| `compare_modes.sh 3500` | the time of every mode; MEM over parts against the monolith |
| `check_cli.py`, `check_cli_windows.py` | the command line against plain Kaiju and against the window's client |
| `check_resume.py` | stopped and resumed MEM and Greedy jobs against the monolith |

The latest runs, all with the search of MetaPool 1.0, which later versions have unchanged:

- Greedy — the matrix, profiles, boundaries and the medium database — with all parts in memory, by levels, and by
  levels with the proteins read page by page: 10,244 object comparisons each, 0 differences.
- `mpgreedy` vs Python: 306 random cases, 0 differences.
- MEM in one pass per part, over 21 pairs of a database and a read set: 0 differences.
- 2,000 real Nanopore reads (MEM, Greedy, Greedy by levels) and 1,792 real read pairs: 0 differences.
- Whole jobs on random small databases, reads and settings of every kind, against plain Kaiju, read by read and table by
  table: 8,041 cases, 13,357 jobs, 3,612,447 answers and 149,695 tables, 0 differences.
- Stop and resume: 39 of 39 criteria; a MEM and a Greedy job killed in the middle of a search and resumed gave the same
  answers; 1,003 random jobs stopped 3,244 times at random moments and gone on with: 258,486 answers, 0 differences. A levels
  group cut in place for a small disk: 47 of 47.

## What is not proven

- Equivalence for arbitrary databases, reads, profiles or another Kaiju version. A paired-end merge that showed no
  difference on 10 pairs proves nothing in general.
- Greedy on a real large database against a monolith of the same database (the nr_euk check above is MEM only).
- Other build profiles: the global suffix order is replayed for MetaPool's own pinned profile
  `kaiju-1.10.3-protein-no-revsort-v1` (stock `mkbwt` without `-s`, every record kept); a reverse-sorted index
  would need its own ranks and checks.
- Floating-point boundaries beyond the cases above.
