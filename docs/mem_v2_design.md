# MEM v2: design

Goal: the same answer as monolithic Kaiju 1.10.3 in MEM mode (status, taxid, length), but without exporting
every occurrence and without the database proteins in SQLite, so that the mode works on nr_euk. (MEM v2
replaced a first design, the MEM v1 «observer» replay.)

## What monolithic Kaiju does (MEM)

`ConsumerThread::classify_length` + `greedyExact` (`bwt/bwt.c:347`):

1. The read's fragments (6 frames, cut at stop codons, SEG) are taken in decreasing length through
   `getNextFragment(best)`. Fragments shorter than the current best match are skipped.
2. In a fragment the end `j` goes from `len-1` down to `L-1`, where `L = max(11, best)`. For each `j` — the
   longest exact match ending at `j`: `InitialSI` and backward extension. Call the match start `i` and its
   length `l = j-i+1`.
   - If `l > L`: the match list is reset, `L = l`.
   - If `l >= L`: the match is added at the front of the list.
   - If `i <= 1`: the loop over ends stops («early stop»).
3. Over all fragments the matches with the largest length `best` remain — in fragment order, and within a
   fragment by increasing `j`.
4. `ids_from_SI`: for each such match the occurrences are taken in suffix-array (SA) order. A taxid is added
   to the set while it has no more than 20 elements, that is at most 21 taxids per read. Then the LCA is
   computed.

## How the parts give the same answer

**Fact 1 — lengths.** Parts hold whole proteins, with terminators between proteins. A string is in the
joined database if and only if it is in at least one part. So the match length in the whole database is
`l(j) = max over parts of l_p(j)`, and the early stop is counted from that maximum too.

**Fact 2 — where a part may stop.** If in part `p` the start for end `j` is `i_p <= 1`, then in the whole
database `i <= i_p <= 1` as well, and the monolith stops no later than that `j`. So each part reports lengths
for `j` from `len-1` down to its own first stop. The monolith needs the ends down to the first stop of any
part, and all of them are reported.

**Fact 3 — the order of occurrences.** The SA order in the whole database is the order by the protein's tail
from the match position, and for equal tails by the protein number (terminators are ordered by input; the
build is without `mkbwt -s`). Within a part the order is the same. So the overall order is a merge of the
parts' ordered lists by the pair (tail, global protein number).

**Fact 4 — 21 taxids per part are enough.** Let a part report, in its SA order, only the first occurrence of
each new taxid and no more than 21 different ones.
- Kaiju's set is the first 21 different taxids in the overall order. Repeats do not change the set, so the
  first occurrences are enough.
- If a part has a 22nd different taxid, then 21 different taxids of the same part already stand before it in
  the overall order. So Kaiju stops before it reaches it.

## Protocol

**Pass 1 — lengths.** Each part's index is loaded once per job. The output is a compact stream:

| Line | Fields |
|---|---|
| `O` | object number, query length |
| `F` | object number, fragment number, fragment (amino acids) |
| `M` | object number, fragment number, the lengths `l_p(j)` for `j = len-1, len-2, …` down to its stop (comma-separated) |
| `U` | object number, end of the object |

The coordinator folds the maximum over parts into a compact state: a byte or varint per end. Once a part is
folded in, its stream can be deleted.

**Decision.** The coordinator repeats steps 1–3 on the maxima and gets `best` and the match list: (object,
fragment, `j`).

**Pass 2 — occurrences**, only for the final matches and only in the parts where `l_p(j) >= best`. A part
finds the interval of the string `fragment[j-best+1..j]` again and walks it in SA order. For the first
occurrence of each new taxid (no more than 21) it writes:

| Line | Fields |
|---|---|
| `L` | object, fragment, `j`, local protein number, position, taxid |
| `Z` | object, fragment, `j`, end of the list (and the mark «exhausted» or «21 reached») |

**Merging.** The coordinator reads the protein tails from the part's protein file through its offset table;
the merge follows fact 3, then the rule «no more than 21» and the LCA. These are the same rules as the earlier
`mem_replay`, but on dozens of elements instead of every occurrence.

## One pass per part

In two passes, pass 2 loads every part's index a second time; on nr_euk 2026 (4–6 parts of ~93 GB) each load takes minutes, and pass 2
lists in one thread. The single pass removes it. With `-W -Y` (patchset `global-search-mem-lengths-v2`) each part also
lists, per object, its **candidates**: the ends where its own longest local length `M_p` occurs, from the interval the
length scan already holds (rows `C`, `L`, `Z`, then `X`; [the patch](../patches/kaiju/global-search-mem-lengths-v2.md)).

**Why the parts that reach the best list every final match.** Let `B` be the monolith's best length.
1. Every end the monolith scans is scanned by every part: the parts take all fragments (`getNextFragment(0)`) in the
   same order, and their ends go down to `min_fragment_length-1` and their own early stop, which is at or below the
   monolith's (fact 2).
2. No part has a longer local match than `B`: an end the monolith does not scan lies in a fragment shorter than its
   best at that time, or below its dynamic `L-1` (length ≤ `j+1 < L ≤ B`), or below its early stop `j_m` (length ≤
   `j+1 ≤ j_m ≤ l(j_m) ≤ B`).
3. So `B` is the largest `M_p`, and a final match `(fragment, j)` with `l(j) = B` is a candidate of exactly the parts with
   `l_p(j) = B`: the parts that hold the word. A part with `l_p(j) < B` holds no occurrence of it. When the monolith finds
   no match, every `M_p` is below the minimum.

**The coordinator** (`mpmem single-fold`, `single-decide`, v5):
- `single-fold` takes the parts in any order. It checks each part's candidates against the part's own M rows (exactly
  its ends with `M_p`, in scan order; every listing complete: the count of Z, distinct taxa, the status rule, the same
  interval width, each occurrence holding the word, suffix order). Per object it keeps the maximum lengths as `fold`
  does, and the candidates of the parts tied at the running maximum of `M_p`, merged per key in suffix order to the
  first 21 taxa (fact 4 holds for a union of parts as for one part); a part with a higher `M_p` replaces them, a lower
  one is dropped at once. It also counts the objects against the input.
- `single-decide` replays `classify_length` on the maxima as `decide` does and checks the argument on every object: the
  best equals the largest `M_p`, and with no final match no part reached the minimum. Each final match must have been
  listed by some part; one with 2^31 or more occurrences refuses the job (Kaiju keeps the interval width in an `int`).
  It writes the decisions and the listing in the format `answer` reads.

**The job** (`runtime/mem_v2_jobs.py`) takes the single pass when the engine is the v2, v3 or v4 build and mpmem is v5
or later, else the two passes (those builds run both). mpmem (from v6 on) reads a pack that does not fit in memory page by
page (`PackReads`, [greedy_levels_design.md](greedy_levels_design.md)); its files are the same byte for byte. The v3 build (`global-search-mem-lengths-v3`) is v2 with each
part's index read in place: Kaiju maps the `.fmi` and populates it once instead of copying it into its own memory
([its patch notes](../patches/kaiju/global-search-mem-lengths-v3.md)); the answers are v2's byte for byte. The v4 build (in use)
is v3 that walks past the last suffix-array checkpoint of an index where the index does not hold it
([its patch notes](../patches/kaiju/global-search-mem-lengths-v4.md)). mpmem refuses cut files, unreadable ones and rows out of
order (`tests/runtime/check_damaged_inputs.py`). The pass's folder is `mem-single`. A checkpoint after each fold (its folder synced before
the earlier state is removed); a checkpoint that is not proven intact starts the pass again from the first part; the
decisions are reused only for the same state.

Checked on the tiny, medium and Nanopore data against the two passes, row by row, and against the monolith
(`tests/runtime/check_mem_single_pass.py`). The keys that parts
list beyond the final ones (25–50 % more on the medium database) are the work spent instead of the second load.

## Parts: contiguous, not interleaved

The proposed partition rule `whole-record-contiguous-v1`: proteins go into a part in order until it reaches its
size. A protein's global number is the start of its part plus its number in the part. A per-protein ledger
(`records.jsonl`) is not needed; instead each part has an offset table (8 bytes per protein) for reading
tails. Joining neighbouring parts when re-splitting keeps the order. (The builders kept the
smallest-residue-total rule with packed proteins, which carry the global ordinals; see
[database_packages.md](database_packages.md).)

## Volumes (an estimate: 10 million reads, 20 parts)

| | Before (observer v1/v2) | MEM v2 |
|---|---|---|
| A part's answer | every occurrence of every end — tens to hundreds of GB on nr_euk | lengths, ~1–3 GB uncompressed per part, deleted once folded in |
| The coordinator's state | SQLite with the database proteins and the occurrences | maxima ~1–2 GB, occurrences ≤ 21 × parts per final match |
| Database proteins in SQLite | yes | no (only reading tails from the disk) |

## Implementation (by steps)

1. ✅ (`patches/kaiju/global-search-mem-lengths-v1.md`; 0 differences from the monolith on 4
   partitions and 6 read sets). **The C++ patch `global-search-mem-lengths-v1`**: the pass 1 mode (lines
   `O F M U`) and the pass 2 mode (requests on stdin, lines `L Z`). Kaiju's ordinary mode does not change.
2. ✅ `native/mem_merge/mpmem.cpp`: `pack`, `fold` (pass 1 streamed, nothing written to the disk),
   `decide`, `collect`, `answer`, `accfilter`. Results:
   - 0 differences from the monolith on tiny and three greedy-runtime partitions (every part order);
   - a medium database of real nr proteins: 108.8 million amino acids, 3 parts, 3,500 reads — 0 differences
     in all 6 orders.

   At 118.6 million amino acids the monolith has one of the lengths of `docs/kaiju_last_letter_bug.md`, so it cannot be the
   reference there. **The coordinator in C++** (a separate small MetaPool program, not
   Kaiju): maxima, the decision, merging occurrences, the LCA. Python only starts the stages and checks the
   files.
3. **Offset tables** in the database builders (and in the streamed nr_euk build) — done as the packed
   proteins.
4. **Checks:**
   - every earlier tiny MEM matrix (every part order) — 0 differences;
   - comparison with the earlier MEM replay, object by object;
   - the medium database (a slice of fresh nr) against the monolith;
   - measuring time and volumes.
5. MEM v2 is checked against the monolith after every change of the search (`tests/runtime/compare_modes.sh`).
