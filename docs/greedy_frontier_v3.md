# Greedy over all parts: the frontier v3 protocol (answers without match places)

The later builds (v4 to v7, below) keep this protocol and give the same answers, byte
for byte.

## In plain words

In the first design, for every question «find the matches of this fragment», every database part sent **every place**
where the match occurs in its proteins (lines `S`) — for every position of the fragment. On a database of 3
million amino acids that was ≈ 7,400 lines per answer, on 30 million ≈ 38,000, and Python checked each line
against the reference protein table. But Greedy's decisions need only the **lengths** of matches, and the
places (to learn the taxid) only for the **final** best matches (up to 20) and only up to the first 21
different taxids.

In v3 the parts answer search questions with lengths only (lines `E`). Once a read's final matches are chosen
and its E-value is accepted, the coordinator asks each part with a separate question `L` to list the places
of those matches **in pages**, and merges the parts in the same global order in which monolithic Kaiju reads
them. As soon as 21 different taxids are collected, it stops.

Result: the volume of answers on 3 million aa fell from 7.45 million lines to 6,339, the time of Greedy in
«lockstep» (one part in memory) from 154 to **8 s**; on 30 million aa from 2,176 to **37 s** (~58 times).
The results equal the monolith in all 328 comparisons of the formal matrix.

## The v3 protocol

| Request | v1/v2 answered | v3 answers |
|---|---|---|
| `N`, `V` | N / V | unchanged |
| `A` (every position of a fragment) | `E` + every `S` for each position | only `E` (the same search code) |
| `B` (the whole seed) | `E` + every `S` | only `E`; «there is a match» = `stop > begin` |
| `T` (a seed with extension) | `E` + every `S` | only `E` |
| `L id WORD SKIP COUNT` (new) | — | `E` of the exact word search + the places with ranks `[begin+SKIP, begin+SKIP+COUNT)` in the part's suffix-array order |

- Worker: [patches/kaiju/greedy-frontier-v3/worker.cpp](../patches/kaiju/greedy-frontier-v3/worker.cpp), patchset
  [global-search-greedy-frontier-v3](../patches/kaiju/global-search-greedy-frontier-v3.md). The Kaiju patch
  (`-P`) is byte for byte the same as in v1/v2. `--protocol` → `kaiju-greedy-frontier-v3`; a session prints
  `R\tkaiju-greedy-frontier-v3-session`.
- The build `1.10.3-greedy-frontier-v3-linux-ubuntu24-v1` (`scripts/build_linux_engines.py --variant
  greedy-frontier-v3`).
- **v4** ([global-search-greedy-frontier-v4](../patches/kaiju/global-search-greedy-frontier-v4.md)):
  the same patch, the same answers and session line byte for byte; its worker answers the requests already waiting
  as one batch in several threads.
- **v5** ([global-search-greedy-frontier-v5](../patches/kaiju/global-search-greedy-frontier-v5.md)):
  v4's answers byte for byte; a thread searches the suffix shared by consecutive B words once, and `--prefetch NEXT`
  drops the part's own file pages after its load and reads the next part into the free memory.
- **v6** ([global-search-greedy-frontier-v6](../patches/kaiju/global-search-greedy-frontier-v6.md)):
  v5's answers byte for byte; each part's index is read in place from its file (mapped, populated once, shared by
  the processes on one part), so `--prefetch` keeps the part's own pages.
- **v7, the one in use** ([global-search-greedy-frontier-v7](../patches/kaiju/global-search-greedy-frontier-v7.md)):
  v6's answers byte for byte, but for the places behind the last suffix-array checkpoint of an index whose protein count is a
  multiple of 32, which such an index does not hold: a listing named protein 0 there, and the coordinator refused the job.

### How the coordinator gets the taxids (`results/greedy_replay.py: listed_taxa`)

v1 read, for each chosen match (in the order of choice), all its places in all parts, ordered by (suffix text,
global protein number), and added taxids while there were no more than 20. v3 does the same, but as a stream:

1. For a match it takes the word (the piece of the query of the match length) and the interval each part
   already answered for that position (`begin, stop`); a part that answered a shorter match does not hold the
   word (its interval is empty).
2. A request `L` with `SKIP=0`, `COUNT=64` goes **to every part** (as any request; the rule «every request to
   every part» is kept). The next pages: `SKIP` grows, `COUNT` doubles up to 4,096.
3. The interval in the `L` answer must **equal** the same part's answer to the original question (this checks
   the answers without `S` after the fact). Every `S` line is checked against the reference table as before
   (number, header, content, order within the part — across pages too).
4. Merging k parts: a place is taken only if no part can still send a place before it (the boundary = the
   smallest last key among the parts that still have places). So the taxid sequence is the same as in v1. At
   more than 20 taxids — stop; no further `L` requests.

Memory: SQLite receives only the listed places of the chosen matches (8,687 places for 3,244 objects in the
formal matrix, against every place of every position in v1/v2). A part's answer is bounded by the page size.

The C++ coordinator `native/greedy/mpgreedy.cpp` does the same and is checked against this Python
reference (`tests/runtime/check_mpgreedy.sh`).

### What changed in the checks

- For v3 search answers Python no longer **sees** every place and cannot check it against the protein table;
  it checks the format, the sequence of positions, the lengths, the interval bounds (≤ the part's BWT length)
  and the B/T rules. Places are checked only for the final matches, and there the `L` interval must equal the
  search answer. This deliberately trades completeness of line-by-line checking for volume; equality with the
  monolith is confirmed by the matrix below.
- `S` lines in an A/B/T answer are a job error in v3 (as any extra line).
- The coverage file `greedy_coverage.jsonl` writes `protocol: kaiju-greedy-frontier-v3`, and an object's
  request count includes `L`. The group summary: `listing_requests`, `listed_occurrences`.

## The formal check: 328 comparisons

The same three series as in [greedy_runtime_validation.md](greedy_runtime_validation.md) (e0/e1/e3 × 4 inputs
× 14 part orders; s64/s66/m12/t2; E-value boundaries), in the strictest mode: budget 0 («lockstep», no part
kept in memory) and **`L` page = 1** (the most pages and merges). Each case — against monolithic upstream
(status/taxid/score and the hidden best score through `-d`) and the same case on v2: for every object its
questions in order and every part's answers are equal byte for byte once v3's `L` questions and v2's `S`
lines are removed (`run_linux_greedy_jobs.py --compare-frontier-build-id … --listing-page 1`).

| Series | Comparisons | Objects | Differences from the monolith (fields / hidden score) | Objects checked against v2 | Differences from v2 | `L` requests / places |
|---|---:|---:|---:|---:|---:|---:|
| Matrix e0/e1/e3, 14 orders | 168 | 2,436 | 0 / 0 | 2,436 | 0 | 3,468 / 6,720 |
| Profiles s64/s66/m12/t2 | 48 | 696 | 0 / 0 | 696 | 0 | 975 / 1,911 |
| E-value boundaries | 112 | 112 | 0 / 0 | 112 | 0 | 56 / 56 |
| **Total** | **328** | **3,244** | **0** | **3,244** | **0** | **4,499 / 8,687** |

On the tiny test database the gain is small (v3 842 s against v2 970 s over all cases) — it has few places.
v3 had more index loads in the matrix (13,380 against v2's 11,400): `L` questions lengthen an object's chain of
questions, and the number of «lockstep» batches equals the longest chain. With the ordinary page of 64 there
are almost no such extra batches (in the benchmark below the loads equal v2's).

Unit tests `tests/unit/test_greedy_listing.py`: v3 results equal v1 at pages 1/2/3/64 and in «lockstep»; the
21-taxid limit works; the test is built so that a wrong merge of parts changes the taxid (verified by a
deliberate break); `S` lines in an A answer, an `L` interval mismatch and an incomplete page are errors.

## Before and after: the low-RAM benchmark

A synthetic database (deterministic seed 20261020), 3 parts, 16 reads, the default Greedy profile; every mode
equals the monolith (12 of 16 classified).

**3 million aa** (a part's index 1.3 MB):

| Mode | Time | Index loads | Lines in the parts' answers | Answer volume | Peak RSS of the engines |
|---|---:|---:|---:|---:|---:|
| v1 (a process per request) | 179.0 s | 1,005 | 7,445,304 | 265 MB | 4.9 MB |
| v2, all parts in memory | 150.6 s | 3 | 7,445,304 | 265 MB | 16.2 MB |
| v2, 1 part + «lockstep» | 153.3 s | 135 | 7,445,304 | 265 MB | 10.8 MB |
| v2, 0 parts, «lockstep» | 154.3 s | 201 | 7,445,304 | 265 MB | 5.4 MB |
| **v3, all parts in memory** | **2.8 s** | 3 | 6,339 | 0.17 MB | 16.2 MB |
| **v3, 1 part + «lockstep»** | **6.3 s** | 135 | 6,339 | 0.17 MB | 10.7 MB |
| **v3, 0 parts, «lockstep»** | **8.1 s** | 201 | 6,339 | 0.17 MB | 5.4 MB |

**30 million aa** (a part's index 13.1 MB; only the lowest-memory mode):

| Mode | Time | Index loads | Lines in the answers | Answer volume | Peak RSS |
|---|---:|---:|---:|---:|---:|
| v2, 0 parts, «lockstep» | 2,176 s | 462 | 80,544,038 | 2.94 GB | 18.8 MB |
| **v3, 0 parts, «lockstep»** | **37.2 s** | 462 | 8,724 | 0.22 MB | 18.8 MB |

v3 has ≈ 1,000 times fewer answer lines, and their number hardly grows with the database (6,339 → 8,724 with a
10 times larger database), while v2's grows with it (7.4 → 80.5 million). Requests to the parts grew slightly
(1,005 → 1,041 and 2,112 → 2,148: one `L` per final match of each classified read, 12 in all). The engines'
memory did not change. Now the time is set by index loading in «lockstep» (8.1 against 2.8 s with all parts in
memory).

## The check on an installed runtime

The three series were repeated **on the installed code** (`src/` copied byte for byte, every
file equal to the runtime manifest's `files_sha256`; run by the runtime's own Python), with the same
arguments: budget 0, `L` page 1, comparison with the monolith (including the hidden score through `-d`) and
with v2 per object.

| Series | Comparisons | Objects | Differences fields / hidden score / v2 protocol | Time |
|---|---:|---:|---:|---:|
| Matrix e0/e1/e3, 14 orders | 168 | 2,436 | 0 / 0 / 0 | 23 min |
| Profiles s64/s66/m12/t2 | 48 | 696 | 0 / 0 / 0 | 8 min |
| E-value boundaries | 112 | 112 | 0 / 0 / 0 | 5 min |
| **Total** | **328** | **3,244** | **0** | |

The matrix runs again after every change of the search (`tests/runtime/greedy_checks.sh`).

## Limits

- The worst case for `L` is a short final match with a huge number of places of one taxid: then there are many
  pages (each bounded by 4,096 lines), but memory and the answer stay bounded.
- With all parts in memory, index loading costs nothing; when they do not fit, Greedy by levels
  ([greedy_levels_design.md](greedy_levels_design.md)) loads each part once per pass instead of per batch.
