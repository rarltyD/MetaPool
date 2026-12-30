# Greedy in the application: how it runs and how it was validated

What holds today for a Greedy job over all parts, and the evidence behind it.

## How a Greedy job runs

- Mode «Greedy: all parts (frontier)». The patched worker `global-search-greedy-frontier-v3` (Kaiju 1.10.3, commit
  `a36cd21d…`) prepares the reads with `-P` — translation, SEG, the fragment queue and the potential scores, exactly
  as stock Kaiju — and answers index requests per part. The coordinator `native/greedy/mpgreedy.cpp` (its Python
  reference `results/greedy_replay.py`) owns the one global queue and the best score
  ([greedy_frontier_v3.md](greedy_frontier_v3.md)).
- Every request goes to **every** part, including parts without a match; a decision is made only after each part
  has answered, an empty interval included. A missing part or a failed answer never counts as empty.
- What is kept from stock Kaiju: the FIFO order of equal priorities, lazy SEG with its strict length rule, the
  `samelen ? samelen : next` walk, the unsigned/signed arithmetic of variants, the caps of 20 SIs / 21 taxids, the
  native E-value with the global database length and the pair `query_len` computed as `len1/3 + len2/3`.
- Reads are processed in chunks; a chunk is certified only when every part has answered for all its objects, and
  its files and SHA-256 are kept. A stopped job resumes from the last certified chunk; an unfinished chunk is
  recomputed. Inputs, the database, taxonomy, profile, engine and runtime are pinned for the whole job; a mismatch
  refuses to continue instead of substituting another engine.
- When the database does not fit the RAM limit, Greedy loads the parts by levels
  ([greedy_levels_design.md](greedy_levels_design.md)); the limit refuses a job, it never drops candidates.

## Evidence

The formal native series (9 October 2026; every part order actually run, none replayed from saved answers), against
unpatched upstream with the same parameters and SEG on:

| Series | Profiles and coverage | Comparisons | Objects compared | Differences |
|---|---|---:|---:|---:|
| Full matrix | e0/e1/e3; tiny SE/PE and adversarial inputs; all 14 orders | 168 | 2,436 | 0 |
| Extra profiles | s64/s66/m12/two threads; first order of each scheme | 48 | 696 | 0 |
| E-value boundaries | SE/PE, the default and the native exact value ±1 ULP; all 14 orders | 112 | 112 | 0 |
| **Total** | **status, taxid, score and the hidden best score before E-value** | **328** | **3,244** | **0** |

- The 3,244 comparisons repeat 58 test objects (plus 2 E-value inputs) across profiles and orders; they are not
  independent biological samples.
- For `U` the hidden best score came from native upstream `-d`, not from the missing field or a formula. The `-d` log
  runs with one thread to tie lines to objects; the ordinary two-thread control must give the same table.
- The window's own path (real Tk callbacks, the Windows client, the WSL worker): Greedy over 2/3 parts against
  upstream, 74 objects, 0 differences; Stop and resume of the same job, 33 objects, 0 differences, the finished first
  32 kept with their checkpoint. Separate client checks confirmed a real SIGTERM of the native frontier on cancel and
  on EOF, with no partial result published.
- Replacing the engine with an ordinary build, or changing a copy of the FMI, the prepared source or an engine file,
  was refused by four native guard checks.

What every release repeats: `tests/runtime/greedy_checks.sh` (the matrix, profiles, boundaries and the medium
database against the monolith) and `tests/runtime/check_mpgreedy.sh` (C++ against Python); see
[equivalence_report.md](equivalence_report.md) for the latest results.

## Limits

- No proof for arbitrary data, profiles or Kaiju versions. The earlier negative result of merging local maxima
  stays negative; the frontier does not turn it into a success.
- Greedy has not been compared with a monolith of a real large database.
