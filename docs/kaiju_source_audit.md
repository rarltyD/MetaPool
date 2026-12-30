# Kaiju source audit for MetaPool

Object: the Kaiju sources in `vendor/kaiju-1.10.3`; `src/version.hpp:7` reports `1.10.3`. The official
`refs/tags/v1.10.3` (checked with `git ls-remote`) points to `a36cd21d1c04d17a4f7e3744c17e8e8508e69e3b`; every one
of the 134 files was compared with that checkout (`source-lock.json`). A folder name or a version string alone does
not prove a match with the upstream commit.

This document is a reading of the code, written on 5 October 2026 before MetaPool's search over parts existed.
**Experimental results and the commands run are in [equivalence_report.md](equivalence_report.md)**; a prediction
from the code is never called an executed test. Unchanged monolithic Kaiju of this version is the computational
reference, including its limits and its selection order. What the findings led to is at the end.

## 1. What stands in the way of a simple merge

| Mechanism | Code | Consequence for independent runs per part |
|---|---|---|
| MEM early stop | `src/bwt/bwt.c`, `greedyExact`, lines 355–376 | The loop also stops when a match starts at position 1. An equal match at another query end can appear in a single part's result but not in the monolith's. |
| Greedy: the starting candidates depend on the whole database | `src/bwt/bwt.c`, `maxMatches`, lines 267–292; `ConsumerThread.cpp:454–477` | A longer exact seed of one record hides a shorter seed of another record at the same query end. After splitting, new extensions with mismatches and a higher score can appear. |
| E-value depends on the index size | `src/Config.cpp:20`; `src/ConsumerThread.cpp:500–511` | The same score passes the filter in a small part but may fail in the whole index. |
| The taxid limit applies before the LCA | `src/Config.hpp:35`; `src/ConsumerThread.cpp:802–833` | The monolithic LCA is computed over a capped set of taxids. An LCA of local LCAs can include other taxa. |
| The limit on equal Greedy SIs | `src/Config.hpp:34`; `src/ConsumerThread.cpp:786–789` | Only the first 20 intervals of an equal score are kept. This affects classification, not only printing. |
| The order of the files in `kaiju-mergeOutputs` | `src/kaiju-mergeOutputs.cpp`, `calc_lca`, lines 383–398 | With equal scores the answer can depend on the file order if the second taxid is an ancestor of the first. |

So the rule «take the largest local length/score, on a tie take the LCA» needs checking even for MEM. Agreement on
an ordinary tiny database is not a general guarantee. Fixing these quirks in the monolithic reference would change
MetaPool's contract.

## 2. Input, translation, SEG and fragment preparation

The main executable is `src/kaiju.cpp`; one object is handled by `ConsumerThread::doWork`,
`src/ConsumerThread.cpp:630–745`.

- Defaults: Greedy, `m=11`, `s=65`, `e=3`, `seed_length=7`, SEG on, `E=0.01`; set in `src/Config.hpp:33–48`.
- `-a mem` sets MEM and switches E-value off (`kaiju.cpp:77–79`). The mode should be passed once: a later
  `-a greedy` does not bring back `use_Evalue=true` (`81–82`). This is a subtlety of repeated arguments, not a
  checked user profile.
- `strip` removes non-letter characters of the input sequence (`src/util.cpp:25–31`). Protein input (`-p`) is also
  upper-cased and split at characters outside the 20 standard amino acids (`ConsumerThread.cpp:659–695`). For
  example, `X` splits fragments; `*` is removed before that. Keeping the raw lines instead of the actually prepared
  protein records is not enough for comparing indexes.
- DNA is translated in the forward and reverse frames. `getAllFragmentsBits` (`ConsumerThread.cpp:190–270`)
  splits the translations at stop and unknown codons. The fragment queue is sorted by MEM length or by Greedy's
  potential diagonal BLOSUM62 score (`ConsumerThread.hpp:83`).
- SEG runs when a fragment is taken in `getNextFragment` (`ConsumerThread.cpp:272–342`) and re-queues the unmasked
  pieces. Here a length is accepted with `> min_fragment_length` (`298`, `312`), whereas the original fragments are
  accepted with `>=`; a separate boundary for the fixture. SEG depends on the query, not on the index contents; it
  must not be switched off for the sake of agreement.
- Greedy fragments created after a substitution are already marked `SEGchecked=true` (`ConsumerThread.hpp:58`);
  variants get no second SEG.

## 3. MEM: what exactly is maximised

`ConsumerThread::classify_length` (`ConsumerThread.cpp:543–628`) takes fragments while their length is not below
the one already found. On a tie the search continues: the check in `getNextFragment` uses `<`, not `<=` (`278`).
The current lower bound is `max(m, longest_match_length)`; the search calls `greedyExact(..., -1)` (`562`).

`greedyExact` (`bwt.c:347–380`) walks the query ends right to left with step 1 (`jump=-1`), does a backward FM
extension and keeps only the intervals of the globally longest length, linking equal ones through `samelen`.
Shorter intervals are dropped (`365–374`). In `classify_length` equal maxima of different fragments are added to
one vector (`574–590`), then taxids are taken from every kept interval (`606–607`).

**An essential boundary:** `if (i<=1) break` (`bwt.c:376`) also ends the walk when a match starts at position 1.
A possible minimal counterexample: a diverse query `Q` of length 30; two records `Q[1:]` and `Q[:-1]` with
different taxids. The monolith first finds the suffix of length 29 and does not look at the earlier query end with
the equal prefix; a separate index of the prefix finds it. Exactly such a case is needed next to ordinary exact
matches. The result of running it is given only in the experiment report.

The extra MEM column is `longest_match_length` (`ConsumerThread.cpp:616`). A failed or unfound result is written
as `U\tname\t0`, without a length (`734`); the missing length must not be passed off as a known score of 0 before
filtering.

## 4. Greedy: seeds, substitutions and stops

`classify_greedyblosum` (`ConsumerThread.cpp:424–541`) keeps one queue of fragments with a potential upper score.
Taking fragments stops when the best possible remaining score is below the current best score (`431`,
`getNextFragment:278`); equal potential scores are allowed.

The first exact search is `maxMatches(..., seed_length, 0)` (`454`): the argument `0` disables the limit on the
number of starting matches at this level. But this is not a full list of matches with every protein. In
`bwt.c:267–281`, for each query end the **longest** exact backward match over the whole index is built, and it is
added only if its start is smaller than the previous start (`278`). The loop also ends at `i<=1` (`292`).

For each chosen SI Greedy substitutes the character right before the seed (`ConsumerThread.cpp:468–477`), trims
the right tail when needed, and tries to continue to the left. `addAllMismatchVariantsAtPosSI` (`346–395`) uses the
fixed substitution list from the constructor (`ConsumerThread.cpp:12–30`), BLOSUM62, the limit `e` and the current
best score. A variant is queued only with a non-empty `UpdateSI` and a high enough potential score (`373–378`); when
the score is too low the substitution loop stops (`391`).

Variants that already carry substitutions call `maxMatches_withStart` (`445–449`); `bwt.c:298–335` continues the
single kept interval from the already matched suffix. At the last allowed substitution `m` must be reached; at
intermediate steps the seed length already reached is enough. This is an ungapped heuristic with substitutions;
no summing of independent hits and no gap extension were found here.

The score is the sum of diagonal BLOSUM62 values over the found string plus the accumulated substitution correction
(`calcScore`, `397–420`). `eval_match_scores` (`751–797`) recursively scores `samelen` and long enough `next`,
replaces earlier results on a higher score and keeps equal ones up to the limit of 20 SIs.

A predicted counterexample to independent runs: `Q` of length 40; record A is an exact last suffix of length 14;
record B is almost the whole Q with one substitution before an exact last suffix of length 7. The monolith picks
seed A at the last end and does not see seed B at the same position. In an index with B only, the seed of length 7
can be extended through the substitution to a full match, giving a new best score. The fixed SEG/E/m/s/e are kept
when this hypothesis is checked.

An open question: the walk that generates variants uses `samelen ? samelen : next` (`477`), not a recursive walk
of the tree. When both branches exist, short `next` may miss the extension generation. Scoring of found matches in
`eval_match_scores` is recursive. A conclusion about the effect of this walk needs a specially built case.

## 5. E-value and what is lost before the output

`Config::init` sets `db_length = bwt->len - bwt->nseq` (`Config.cpp:20`). `init_suffixArray` sums the protein
record lengths plus one terminator per record (`src/bwt/suffixArray.c:141–155`); so for an ordinary protein index
this is the sum of the **prepared** record lengths, duplicates included. Build padding must not be added to it by
hand.

The constants in `ConsumerThread.hpp:41–44`:

```text
lambda = 0.3176
ln(K) = -2.009915479
ln(2) = 0.6931471805
bitscore = (lambda * best_score - ln(K)) / ln(2)
E = db_length * query_len * pow(2, -bitscore)
```

The code does exactly `pow(2, ...)`, not the algebraically equal `exp(...)`. A strict boundary check must also keep
the numeric operations, the precision and the case `E == threshold`: only `E > threshold` is rejected
(`ConsumerThread.cpp:503–507`).

`query_len` is the length of the protein input before it is split into allowed fragments (`660`), or
`len(R1)/3 + len(R2)/3` for a DNA pair (`698`, `704`). Pair sides too short for the search and regions that gave no
fragments also count. It is not the length of the best match.

The filter is applied **once, after the best score is chosen and before the taxids are taken** (`500–515`). If E is
too high, 0 is returned and the final `U` line carries neither the rejected best score, nor taxids, nor query_len.
The Greedy output of single indexes with the ordinary `-v` is not a full record of the internal candidates. The CLI
has no option for a global database length (`kaiju.cpp:74–190`).

An external re-filter of the accepted local classified results with the global length can remove a particular U/C
error caused by E-value, since a local database is not larger than the global one. It does not restore the seeds,
ties, selection order and taxids hidden by the global heuristic or lost to the limits. So such a partial repair
does not prove Greedy equivalence.

## 6. Equal matches, limits and the LCA

Three limits from `Config.hpp:34–36` must be told apart:

1. `max_matches_SI=20`: only Greedy keeps at most 20 SIs of an equal best score (`ConsumerThread.cpp:786`). One SI
   can hold many protein records.
2. `max_match_ids=20`: `ids_from_SI` checks `match_ids.size() > 20` **before** each suffix is taken (`805`). So 21
   different taxids can accumulate; after that further taxids are no longer read. This shared set is used for MEM
   and Greedy, also with verbose off.
3. `max_match_acc=20`: the limit of accessions in the printout (`822`). A separate limit that affects the
   diagnostic list, not the LCA directly.

A taxid is read after the last `_` in the header, or from the whole header if there is no `_` (`812–833`). Duplicate
taxids merge in a `std::set`. The suffix order in the index matters under the taxid cap; splitting and record order
can change the selected set. A truncated accession list does not reflect the full set of equal matches, and the
taxid list may already be truncated **inside the classification**.

`lca_from_ids` (`src/util.cpp:194–263`) levels the node depths and lifts them together. Taxids missing from the
taxonomy are skipped when there are several ids (`205–208`); a single taxid is returned directly (`197–198`, also
`ConsumerThread.cpp:538`, `625`). An invalid or incomplete taxonomy must be refused before the run rather than
relying on the same warnings. Cyclic or detached parent chains must be checked by the adapter.

With a full, identical taxonomy the mathematical LCA of a union of sets is associative. The capped upstream sets
and the search order make this fact insufficient to prove a general reducer.

## 7. Paired-end reads and object identity

Both sides of a pair go into one `ReadItem` (`kaiju.cpp:333–388`). `doWork` puts the translations of both sides
into one queue (`ConsumerThread.cpp:698–708`). The answer is **the best single match among all fragments of both
sides**; equal maxima of both sides take part in the LCA. Scores and lengths of different sides are not added.
E-value uses the total length of both sides in amino-acid units. So classifying R1 and R2 independently and then
applying an ordinary score reducer is wrong for E-value.

The input name drops the leading `@`/`>` and everything from the first space, `/`, tab or CR (`kaiju.cpp:279`,
`303–307`, `317–322`). Names of the second side get the same normalisation and must match in order (`355–361`,
`373–379`). Repeated normalised names are not forbidden. A pair is defined by its position, not by a unique name.
Too few R2 records is an error, too many is a warning (`336–339`, `400–402`). For a strict job MetaPool must detect
both.

The output of several threads is buffered and written under a mutex (`ConsumerThread.cpp:635–638`, `847–855`);
the line order is not the input order. Lossless matching needs MetaPool's own unique ordinal IDs, a map back to the
original names and a separate count of objects. Equal names must never be folded into a dictionary by name.

## 8. Building and loading an index

`src/bwt/mkbwt.c` and `src/bwt/mkfmi.c` build the BWT/SA and the `.fmi`. The ordinary protein alphabet is
`*ACDEFGHIKLMNPQRSTVWYX` with the terminator at position 0 (`mkbwt.c:882–905`). `readFasta` maps sequence
characters through a shared table: unknown letters become the wildcard X, non-letters are skipped
(`sequence.c:68–96`; `readFasta.c:145–149`). The case-sensitivity setting must be the same when building every
index.

Records are not deduplicated in the code read: each keeps its own sequence ID and length. The header is split from
the description at a space or tab (`readFasta.c:74–78`). The reader first limits a line to about 1000 characters
(`49–69`), then SA serialisation further cuts the ID to 255 bytes (`suffixArray.c:231–239`). A taxid in a long tail
can be lost; the validator of prepared records must exclude this case.

`mkfmi.c:63–77` writes the BWT header, the SA, then the compact FMI. The header holds the length, the number of
records and the alphabet (`bwt.c:40–58`), but no Kaiju version, upstream commit or checksums. `IndexType` is a
native `long int` (`src/bwt/common.h:11`); integer fields are written with native `fwrite`, without an explicit byte
order (`bwt.c:41–44`; `suffixArray.c:263–275`). So compatibility between Linux LP64 and Windows LLP64 cannot be
assumed from the same Kaiju number.

`readIndexes` loads the SA and FMI into memory (`bwt.c:78–85`); `read_suffixArray_body` `malloc`s the whole stored
array (`suffixArray.c:318–320`). The `.fmi` is read by `readFMI` (`src/util.cpp:265–275`). The path studied has no
mmap, no lazy loading of independent parts and no check of a version signature. The bundled `kaiju-multi` handles
several **samples on one index**, not several indexes (`src/kaiju-multi.cpp:301`, `511–515`).

A future adapter holding several FMIs in one process must allow for one more quirk: `compactfmi.c:68–89` keeps
`lcode/ncode` in shared static arrays, and `read_fmi` refills them from the index-specific `startLcode`
(`165–169`), which depends on the symbol frequencies (`109–146`). Loading a second index can change the decoder of
the first; one cannot simply create several `FMI*` and treat them as independent. Separate CLI processes isolate
this state.

The taxonomy's memory also matters: `parseNodesDmp` (`util.cpp:79–92`) reserves a hash map for 2 million nodes. A
RAM budget must be measured with the taxonomy, the queue, the threads and the temporary structures, not from the
`.fmi` size alone.

## 9. The stock `kaiju-mergeOutputs`

`src/kaiju-mergeOutputs.cpp` reads two files in step, line by line, compares the names and requires the same order
(`110–213`). `-s` uses the fourth column; without it the score is ignored. Classified wins over unclassified. With
two C lines the larger score wins; an equal score with different taxids is resolved by `-c`, by default `lca`
(`215–274`). A repeated merge accepts four-column output: the extra accession and match lists are dropped
(`274–288`).

`calc_lca` (`355–399`) is its own implementation, different from `util.cpp::lca_from_ids`: it first builds the
lineage of the first node, then **always lifts the second node one level before checking membership**
(`392–395`). For the chain `11→10→1` with equal scores:

```text
merge(11, 10) -> 1   // the expected mathematical LCA: 10
merge(10, 11) -> 10
```

This is a conclusion from reading the code; the executed example is in the report. A prototype needs its own
correct LCA reducer and a differential check of the stock tool. Parsing errors or a different number of lines often
lead to `break` followed by `return EXIT_SUCCESS` (`116–212`, `322`); one exit code is not enough to confirm that a
result is complete.

## 10. The allowed direction of repair and the audit's limits

First stock external Kaiju and a simple reducer are checked. Separately, an external repeat of E-value with the
global size of the prepared database is possible, with the same threshold and SEG on. That is a limited repair of
one mechanism.

The general contract requires keeping the observed **monolithic search semantics**, not widening the reference's
search or lifting its limits. If the final lines of local runs lack the needed information, a reducer cannot
restore it. A minimal modification must be tied to the upstream commit, kept as a separate patchset, have its own
build_id and a capability protocol. Possible research paths were an extra protocol for the search state and the
global selection, or one logical FMI with bounded memory; neither was declared implemented or checked here.

Not checked by this reading of the sources: running a large NCBI database, behaviour under a RAM limit, another
version, database updates, the native Windows/WSL GUI, crash recovery, the full set of floating-point boundary cases
and every possible suffix order with duplicates. The list of tiny checks actually run is in the experiment report.

## What came of it

- The first experiment confirmed the predicted counterexamples for both MEM and Greedy: independent search per part
  plus a merge of local maxima is **not** equal to the monolith ([equivalence_report.md](equivalence_report.md)).
- MEM over all parts: the patchset `global-search-mem-lengths-v1` exports every endpoint's match length (pass 1)
  and the places of the final matches (pass 2); the coordinator `native/mem_merge/mpmem.cpp` replays
  `greedyExact`, the global suffix order and the 21-taxid cap ([mem_v2_design.md](mem_v2_design.md)).
- Greedy over all parts: the patchset `global-search-greedy-frontier-v3` exports the prepared query queue (`-P`)
  and answers interval requests per part; the coordinator `native/greedy/mpgreedy.cpp` (reference:
  `results/greedy_replay.py`) owns the single global queue, keeping the FIFO order of equal keys, lazy SEG, the
  `samelen ? samelen : next` walk, the caps of 20 SIs / 21 taxids and the native E-value with the global database
  length ([greedy_frontier_v3.md](greedy_frontier_v3.md)).
- Reads and pairs carry MetaPool's own ordinal IDs; repeated names are never merged; the protein ledger keeps the
  global ordinal of every record; headers with control characters are refused; builds use `mkbwt -l` against the
  short-ID allocation issue found in `readFasta` ([database_packages.md](database_packages.md)).
- Several FMIs are never loaded into one stock process; each part runs in its own process or session.
