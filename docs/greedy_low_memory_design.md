# Greedy without all parts in memory: research

The research behind Greedy by levels ([greedy_levels_design.md](greedy_levels_design.md)).

## The problem

The Greedy protocol (frontier v3) asks the parts questions step by step of Kaiju's search: ~279 sequential
questions per read on average, each to every part. On a laptop, where parts load one at a time, that is
thousands of passes over all parts: weeks for nr_euk. A way with a few passes is needed.

## The key property of Kaiju 1.10.3's search (Greedy)

`ConsumerThread::classify_greedyblosum` keeps candidates (fragments and variants with substitutions) in a
`multimap` by key — an upper bound of the score — and takes the candidate with the largest key while the key
is ≥ the current best score `best`.

1. The score of any match of a candidate is ≤ its key (the sum of positive BLOSUM62 diagonal entries over part
   of a fragment ≤ the sum over the whole fragment).
2. A child's key is strictly below its parent's: a substitution lowers the score (in BLOSUM62 the diagonal is
   the strict maximum of its row), a cut-off tail removes positive terms; pieces after SEG are also smaller than
   the whole.
3. Hence every candidate with a key ≥ the final best score b* is taken before any with a key < b*, and by then
   `best` already equals b* — **Kaiju processes exactly the candidates with a key ≥ b***.

**Consequence.** If the cut-off (choosing the next candidate and admitting variants with a substitution) is
frozen at any B ≤ b*, the result is the same: the extra candidates with a key < b* give no match with score b*
and do not change the order of the candidates with a key ≥ b*.

**Experiment** (Kaiju 1.10.3 from `vendor/` with an experimental patch
that freezes the cut-off, the medium database, 3,500 reads, the default
Greedy profile `-e 3 -s 65 -E 0.01`, SEG):

| Run | Candidates processed | Answers |
|---|---:|---|
| plain Kaiju (upstream) | — | SHA-256 `fb5acfd2…` |
| the patch without settings | 52,518 | the same SHA-256 |
| the cut-off frozen at each read's b* | 52,518 (the same number for all 3,500 reads) | the same |
| the cut-off frozen at b0 (the best score without substitutions) | 85,892 (×1.64) | the same |

b0 ≤ b* for all 3,500 reads.

## An algorithm with 3 passes over the parts

- **Pass 0 — matches without substitutions.** Each part searches the exact maximal matches of every original
  fragment (as the v3 question `A`). The coordinator merges the parts and gets b0 — the best score without
  substitutions over the whole database. Each fragment is either processed by Kaiju (and then its exact matches
  are scored) or has a key < b*, so b0 ≤ b*.
- **Pass 1 — the search tree.** Each part builds Kaiju's search tree for each read itself, with the cut-off
  frozen at b0, and writes the answers for each node: the path, i.e. the substitutions (position, letter,
  cut); the matches; the suffix-array intervals. The coordinator merges the trees by path and replays Kaiju's
  loop over the joined tree:
  - the order of equal keys;
  - the walk `samelen ? samelen : next`;
  - the limit `max_matches_SI = 20`;
  - E-value by the length of the whole database.
- **Pass 2 — the places of the final matches** (as the question `L` in v3): taxids in the global suffix order,
  up to 21 different ones.

A 2-pass variant: each part takes its own part's b0 (≤ b0 ≤ b*). Pass 0 is not needed, but there is about
twice the work (the table below).

### Why the merge is exact (arguments, not yet checked by a prototype at the time)

- The match length over the whole database at each place = the maximum over parts. The branch «a substitution
  at the break point» of the whole database exists only in the parts where the match is as long as the whole
  database's. The other parts do not hold that string, so their contribution is empty.
- `maxMatches` records a match if its start is left of the last recorded one (`i < cur->qi`) and stops on
  reaching the start. If a part gives the longest match at a place the whole database records, the part records
  it too: its «last start» is not left of the whole database's. A part stops its walk no earlier than the whole
  database.
- Kaiju branches only by `samelen ? samelen : next`, so a part has to branch **in every** one of its matches:
  the shape of a part's list is different. The coordinator applies Kaiju's rule to the whole database's list.
  Measured: only +1–4 % of the work.
- A substitution is admissible over the whole database = «yes» in at least one part that gives the longest
  match.

## The cost: the parts' work relative to the monolith

Candidates processed, summed over the parts (branching in every match):

| Parts | Cut-off b0 over the whole database (3 passes) | The part's own b0 (2 passes) |
|---:|---:|---:|
| 3 | ×2.97 | ×5.61 |
| 10 | ×5.33 | ×11.0 |
| 20 | ×8.23 | ×17.0 |

Growth ~ P^0.54. For nr_euk's 47 parts — an estimate of ×~13 (3 passes) / ×~27 (2 passes). It is an upper bound
by the number of candidates: in a small part each candidate's search is shorter (matches are shorter).

## An estimate for nr_euk on a laptop

- Loading the parts: 3 passes × 47 parts × 5–10 s ≈ 12–24 min per batch of reads (instead of thousands of
  passes).
- Compute: ~×13 of monolithic Greedy's CPU time. The monolith's own time on nr_euk
  has to be measured with plain Kaiju on a PC that holds the whole index.
- The parts' intermediate answers: an estimate of ~10–20 GB per 1 million reads. The batch size is a trade-off
  between disk and the number of loads.

## What became of it

The implementation took a different route: instead of a patched tree pass, the levels of substitutions are
asked with the existing v3 questions (A, B, T, L), parts answer whole batches through their sessions, and the
C++ coordinator replays Kaiju's loop from folded answers. The b0 cut-off is the result of this research. See
[greedy_levels_design.md](greedy_levels_design.md) for the design and its checks against the monolith.
