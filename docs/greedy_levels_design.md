# Greedy by levels: design

Goal: Greedy over all parts without all parts in memory (PCs from 64 GB), faster than before on all reads
(Illumina and Nanopore), with a result byte for byte equal to monolithic Kaiju.

## Why the earlier Greedy was slow

The coordinator (`mpgreedy`, the frontier v3 protocol) repeats Kaiju's loop and asks the parts one search step
at a time. A read's questions form a **chain** (each depends on the previous answer): ~279 on average for a
short read, ~2 per base for a long one. Each question waits for every part. So all parts had to be in memory at
once (~210 GiB on nr_euk), otherwise there are thousands of part loads.

## Observation 1: questions are pure functions of a string

The part's worker (`patches/kaiju/greedy-frontier-v3/worker.cpp`):
- `A q` — for each position j the longest match ending at j (start, length, the part's SA interval);
- `B q` — an exact search of the whole word; `T q offset` — a seed of the last `offset` letters, then backward
  extension as far as it goes;
- `L q skip count` — the places of a match (a page); `N`, `V` — without the index.

An answer depends only on the query string and the part's index. So one part, loaded alone, can answer **any
set of questions known in advance** in one pass.

## Observation 2: the cut-off can be frozen at b0

Kaiju 1.10.3 Greedy processes exactly the candidates with a key ≥ b* (the final best score); with the cut-off
frozen at any B ≤ b* the result is the same (an experiment gave the same output). b0 — the best score of exact
matches (no substitutions) — is ≤ b*.

## Algorithm: levels instead of chains

With the cut-off b0 the set of questions the search can ask is defined **by levels of the number of
substitutions**, not by the queue order:

- **Level 0:** `A` for every fragment of every read (6 frames, pieces after SEG) — one pass over the parts. The
  coordinator merges the answers (the longest match over the whole database at each position = the maximum over
  parts), builds Kaiju's match lists and computes each read's b0.
- **Level k = 1…mismatches:** for each node of level k−1 and each of its matches (over the whole database) —
  every substitution at the position before the match with a score ≥ max(b0, min_score) → `T` (and/or `B`)
  questions for all of them in one pass. Impossible variants are answered «no» by the parts.
- **Replay:** the verified coordinator `mpgreedy` plays Kaiju's real loop (the queue by key, the order of
  ties, `samelen/next`, the 20 best, E-value), but takes the answers from the level tables instead of live
  parts. A question missing from the tables is a **job error**, not a guess (this is how completeness of the
  levels is checked).
- **Places (`L`):** for the final matches — one pass over the parts; rare long lists (>1 page before 21 taxids)
  — one more pass for them.

In all ~5–6 passes over the parts (1 + mismatches + L), each as a batch over every read of the job; parts load
as in MEM (one at a time, or N in parallel within the limit).

## Implementation

- **The parts answer through the same pinned `kaiju-frontier --session`** (the engine does not change): a pass's
  question file streams into the part's worker, the answers stream into a fold: `mpgreedy feed |
  kaiju-frontier --session INDEX | mpgreedy fold`. Parallel parts — as in MEM (a sliding window, the limit on the
  sum of RSS).
- **Folding answers instead of keeping them:** A — the longest per position, B — a bit «present in at least one
  part», T — the longest, L — answers whole (there are few). The order of parts does not matter (max/or), so
  parts fold in any order; parallel parts each write their fold and `mpgreedy combine` joins them.
- **Pass files are ordered by read:** each read has a contiguous block of questions per level; the replay goes
  read by read and keeps only the current read's answers in memory — memory does not grow with the job size.
- **Replay in C++** (`mpgreedy session --level REQ:FOLD --listing REQ`, the «oracle»): instead of part sessions,
  answers are synthesised from the folds and go through the same `ingest_line`; a question outside the levels
  is a job error. The planner of the levels is also C++ (byte for byte equal to the earlier Python planner,
  4–5 times faster).
- **In parallel.** Each part's pipeline answers in its share of the job's threads (`kaiju-frontier
  --session INDEX THREADS`, frontier v4: the requests already waiting are answered as one batch in THREADS threads
  and written in request order by a writer thread; the answers are v3's byte for byte; with v3 every part ran in
  one thread). The planner and the two replays run as several processes at once over contiguous ranges of chunks:
  a planner or a session reaches its own rows of the level files by reading past the rows of the chunks before its
  range, so the pieces joined in chunk order are the bytes one process writes. As many run as the memory limit
  holds beside its reserve (`parallel_parts.parts_at_once`): a planner holds one chunk's rows of the earlier
  passes, a session also the parsed taxonomy and the floor of every object of its group
  (`greedy_jobs.chunk_state_mb`, `replay_session_mb`; the largest chunk's share of the level files, taken as its
  share of the chunks' inputs). The window shows each pass's share of its requests answered, once a minute, and
  each replay's share of the reads.
- **Less work per part.** Frontier v5 answers as v4, byte for byte, with two changes
  ([global-search-greedy-frontier-v5](../patches/kaiju/global-search-greedy-frontier-v5.md)). The B words of a
  compact row differ only in their first letter, and a B search ends with that letter; a thread keeps the interval
  of the last B word's suffix and answers the next word with the same suffix with one step from it (about 6 times
  fewer FM-index steps in a B pass of the medium fixture's recorded requests). And `--prefetch NEXT`: once its own
  part is loaded and the session is ready, a part's worker drops its own part's file pages from the page cache (it
  holds its copy) and reads the part that takes its place in the window into it (`LevelPass.run`: `parallel`
  places on in the pass's order; none for the last ones), only when the free memory (`MemFree`) holds that file
  with 1 GiB to spare, so the read never makes the kernel push out or swap a worker's pages. Every other pass takes
  the parts in the reverse order (`greedy_jobs.pass_order`: A forward, 1B backward, 1T forward, …), so a pass
  starts with the part the pass before ended with, while its file is still in the page cache (the last parts of a
  pass read nothing ahead and keep their pages); the folds join by max / or, in any order, and a pass's order is
  fixed by its place in the sequence A, 1B, 1T, … (the same in every group and every attempt), so a resumed pass
  meets the order it began with (an older job's pass in another
  order starts afresh). With 2 or more parts at once, the part that frees a place first is not always the one
  whose follower was read ahead: then a file is read for nothing (disk time, no wrong answer).
  A part's fold is `<pass>.part.<part>`, not `<pass>.fold.<part>`: there a part named `partial` or `combined-2` (names
  the catalog allows) would be the pass's fold so far or a merge's output.
- **A part read in place (the build in use, v7, has the same reader).** Frontier v6 answers as v5, byte for byte
  ([global-search-greedy-frontier-v6](../patches/kaiju/global-search-greedy-frontier-v6.md)): Kaiju maps the part's
  `.fmi` and populates it once, so a load is the file's read, not ~250 million copies into the heap. The index is
  page cache now: `--prefetch` keeps the part's own pages and asks `MemFree` again every 128 MiB. When the
  database does not fit in memory, the job drops a part's pages once its search has ended
  (`read_ahead.FinishedParts`, `logs/greedy-levels-released.jsonl`), but for the last `parallel` parts of a pass:
  the next pass starts with them, and they are dropped after it, or once no pass follows in the group, unless
  the next group's first pass (A, forward) starts with them (after a job's last group they stay for the next
  job, which starts with them too). With 2 or more parts at once, a slow part's worker may read ahead a part
  that another slot has already searched and dropped: a file read for nothing, into free memory only,
  as above; no wrong answer.
- **A short session's mapping can outlive it.** On WSL's 6.18 kernel a worker with 4 or more threads and
  `--prefetch` that ends within ~0.1 s of its start (the T passes and P1 on small parts) leaves its index mapped
  for 30–80 ms after it has been reaped, and `DONTNEED` drops no mapped page. Most likely this is the reference
  the kernel takes when the prefetch thread, the fifth, grows the process's own futex hash (Linux 6.18's
  `futex_ref_drop`: `mmget`, given back by `mmput_async` one or two RCU grace periods later). So a release
  measures what is left of the part (`read_ahead.resident_share`: `mincore` on at most 4,096 sampled pages) and
  drops again after 5, 10, 20 … ms until no more than 1 % is cached, for at most 3 s
  (`read_ahead.drop_released`). The release line says `left`, `tries` and `waited_seconds`
  (`check_in_place_release.py` looks at them).
- **The job** (`runtime/greedy_jobs.py::_run_levels`, `results/greedy_levels.py`): passes A, (B, T) ×
  mismatches, L1, L2, then the replay; checkpoints per pass (a resumed job does not repeat finished passes)
  and inside a pass (`runtime/greedy_jobs.LevelPass`): after each merged part the fold so far is
  kept as `<pass>.fold.partial` with a progress record (the SHA-256 of the requests, the parts in it, the fold's
  own SHA-256), so a stopped job searches only the parts not merged yet; the listing passes keep each part's output
  and its SHA-256. Anything that does not match its SHA-256 is not used and the pass starts afresh. Because the
  folds join by max / or, the kept fold plus the rest equals the fold of a pass never stopped. The window chooses
  levels when all parts do not fit in the limit.
- **Groups.** The questions and folds of every level stay on disk until the replay — on real nr proteins
  ~19 KB per read pair on the medium database (the compact B rows, below) — so a large job is
  searched in **groups of chunks**
  (`runtime/greedy_jobs._LevelGroups`): a group's chunks are prepared, all its passes run, its replay and
  publication follow, and its pass folder is deleted before the next group's chunks are even prepared. Nothing
  in a pass crosses chunks (b0 and the thresholds belong to a read, questions and listings to a chunk), so the
  result does not depend on the grouping; more groups only load the parts more often. A group is as large as
  the disk allows: `platform/disk.planning_room` (Linux's free space, and the Windows drive's plus the blocks
  `ext4.vhdx` already holds), less the 4 GiB floor and one chunk (a group ends on a whole chunk), divided by the
  cost per read — `LEVELS_FIRST_RATIO` bytes per byte of canonical FASTA until a group
  has run (below), then the largest cost a group of this job really took (its least free space against the
  start), × 1.25; that is kept in `work/<run>/greedy-levels-cost.json`. What the job needs to finish is checked on its own
  at every group: the chunks still to publish (`PUBLISHED_PER_OBJECT`) and the results of every read
  (`RESULTS_PER_OBJECT`), and its last group of `MIN_GROUP_OBJECTS` reads after all the others are published, at
  the prior `LEVELS_PRIOR_RATIO` until a group has run.
  Neither coexists with a group's passes — they are deleted before the next group, and the results are written
  after the last — so they are not subtracted from every group's room too. A job that could not finish, or cannot hold even `MIN_GROUP_OBJECTS`
  reads at a time, is refused before it writes. A stopped group resumes as the same group
  (`greedy-levels-group.json`: the same first read and the same size), so its sealed passes are kept; a group
  stopped for space (by the disk guard, by the check before a chunk — `jobs.low_space_error` marks that refusal
  — or by a full disk) is searched anew, and from then on no group of the job has more than half its reads (`at_most`
  in `greedy-levels-cost.json`), but for `MIN_GROUP_OBJECTS`.
  That is written before the plan of the group is deleted: stopped in between, the resume finds a plan larger than it
  may be; and a disk too full even for that file still loses the plan. Passes of any other group
  (a stopped larger one, a partly published one, one of another forced size) are deleted before the room is
  measured; whatever passes a stop after the last publication left behind go when the job finishes, and a resume
  by another method (mpgreedy, with more memory) drops them at its start.
  Planning is optimistic on purpose — it counts blocks of `ext4.vhdx` that
  Linux may not reuse — while the guard keeps to the strict room; a group the guard stops is planned smaller,
  and a Windows drive already below the floor is refused before a group starts, so a resume never loops.
  The window's copies: the window copies a finished job's results to its own folder
  (`controller.delivery`, told by `register_export_cache`), and a turn of an analysis in turns is saved to the
  folder the user chose (the job's manifest names that folder's drive, `output_drive`, kept for a resume). On the
  drive of `ext4.vhdx` those copies need the drive's own free space — the blocks the Linux disk already holds serve
  Linux only — so `RESULTS_PER_OBJECT` per read for each such copy is left out of the planned room, and before every
  group the drive as it shows itself (`platform/disk.room`) must still hold them above the floor, else the job stops
  with `COPY_ROOM_REFUSAL` and resumes once space is freed. A resumed group is checked against what the job needs
  to finish (`levels_need`) too, and never made larger.
  `METAPOOL_GREEDY_LEVELS_GROUP=<reads>` fixes the size for checks (`tests/runtime/check_levels_groups.py`).
- **A group's chunks several at once (`runtime/helpers.py`, `greedy_jobs.ChunkWork`).** The preparation of a chunk
  (Kaiju's `-P`, `mpgreedy prepare`) and its seal (the answers checked, written through to the disk, the checkpoint) touch
  nothing of another chunk, so up to 16 helper processes do them, as many as the job has threads and its memory limit
  holds. The job's own process still reads the reads, decides where a chunk and a group end, and takes the prepared chunks
  in their order. A group is published only when all its chunks are sealed: then they get their names, one rename each. A
  stop before that publishes none of them, so the resumed group is the same one and its passes are kept (published one by
  one, a stop among them would make the group begin with another chunk, whose passes would be searched again). A disk that fills just then keeps them too, once (`_LevelGroups.searched`, `spared` in the plan): the
  search is done and the seals make more room than they take, so a smaller group would search again for nothing. Stopped
  there a second time, the group is planned smaller as any other.
- **A group cut where it stands (`runtime/levels_room.py`).** Every group loads every part again for every
  pass, so a job wants as few groups as the disk allows, and a first group sized by a safe guess is a group lost: on
  nr_euk 2026 such a guess took 525,568 of 11,730,185 pairs, which would all have fitted in one. So the first group is sized by
  what a read is expected to take (`LEVELS_FIRST_RATIO`, 20 bytes per byte of FASTA; measured: 18.5 on nr_euk,
  about 30 on the medium database), and before every pass but A, once its requests are written, `to_come` forecasts
  the rest of the group from the sizes so far: B and T passes grow alike on the four samples measured, so once the
  first T pass is planned the forecast is within a fifth. It is the group's fullest moment: one pass's merge, or the
  end with the listings and the published chunks, not all of them together. When the rest does not fit above the floor (and the window's
  copies), `cut_passes` shortens the requests and folds of the finished passes to the group's first chunks and the
  group goes on with those, never fewer than reach `MIN_GROUP_OBJECTS`; the chunks left out stay prepared and open
  the next group.
  Nothing in a pass crosses chunks, its rows are in the order of the chunks and a fold has one line a row, so the
  first rows of a pass are the pass of the first chunks. That is checked, not assumed: the passes are entered again as
  a resumed job enters them, every request file is planned anew, and a pass is kept only when its requests have the
  SHA-256 the cut wrote. The plan of the smaller group is on disk before anything is cut and the folder's identity
  is written last, so a stop in between only searches the smaller group afresh; the larger group's passes are deleted
  before the room is measured, and are not counted as what the smaller one took. Only passes that this run
  searched or checked against their seals are kept by a cut, for it seals them anew. A late cut costs no pass, only the
  search of the reads left out; a needless one costs a group; so the forecast takes middle figures, not the largest.
  The disk guard stays as it was for what no forecast sees. `logs/greedy-levels-room.jsonl` keeps every forecast.
  `METAPOOL_GREEDY_LEVELS_CUT=<pass>:<reads>` forces a cut (`tests/runtime/check_group_cut.py`).
- **The proteins read page by page.** The final replay reads the mapped packs at
  random, and the kernel brings in the disk's read-ahead window, 8 MiB, for every page that is not cached. When the
  packs are larger than three quarters of the available memory, `PackReads` (`native/common/packed_residues.hpp`)
  turns that off (`MADV_RANDOM`) and asks for the pages of a chunk's listed occurrences together, in the order they
  lie on the disk (`MADV_WILLNEED`): first the arrays a record's number points into, then the residues and names they
  lead to. mpmem does the same for each block of a part's answers and for the occurrences of earlier parts it is about
  to order them with. A pack that fits in memory is read as before. All of it is advice to the kernel: a row the
  read-ahead cannot read is left to the code that refuses it. `--pack-reads windows|pages` (checks:
  `METAPOOL_PACK_READS`) forces either way; the tools' logs say which was taken and what was read.
- **Compact B rows.** The substitution variants of one candidate differ only in their
  first letter, and their B questions, a row each, would be most of a group's disk. `mpgreedy plan` writes consecutive B
  keys with the same rest of the word as one row `CHUNK<TAB>b<TAB>LETTERS<TAB>SUFFIX` (its fold: one 0/1 per
  letter); `feed` sends the same numbered frontier requests, `fold`, `combine` and both cursors (the planner's
  and the oracle's) expand it, in order, to exactly the rows it stands for, and refuse a row whose letters or
  bits do not match. The Python mirror (`results/greedy_levels.compact_rows`, `expand_b_row`) writes the same
  bytes. Rows of the plain form are read too. Measured on the medium database (8,151
  pairs of 2x250 from a real metagenome): a levels job's own files at their largest take 19.1 KB per pair with
  compact rows against 72.6 KB without — 3.8 times less; the T questions are then the largest share. The prior of 280
  bytes per canonical byte (about 150 KB per pair) only decides whether a job may start. `fold` reads a part's answers as strictly as the
  lockstep coordinator does: the endpoints of each request in order, each interval well formed, and no request
  closed before its last endpoint, so no candidate is dropped without a word (`tests/runtime/check_level_fold.py`).
- **Further speed-up, if measurements ever need it:** ~117 B questions per read per level — a part could take a
  whole node and try the substitutions itself through `UpdateSI`; that is a worker patch (a new engine build).

## Measurements and checks

The prototype. The medium
database, 9 parts, 3,500 Illumina reads, parts one at a time:

| Pass | Requests | Time |
|---|---:|---:|
| A (level 0) | 28,653 | 15 s |
| B / T of level 1 | 408,907 / 27,011 | 22 / 2 s |
| B / T of level 2 | 435,316 / 23,738 | 27 / 2 s |
| B / T of level 3 | 388,570 / 20,683 | 26 / 2 s |
| L (places) | 2,964 + 29 | 1 s |

- The result = the earlier Greedy over parts (= the monolith): 0 differences, 2,940 classified.
- **Not one request outside the level tables** in `mpgreedy`'s replay — the levels cover everything.
- Walking matches for substitutions is as in Kaiju (`samelen ? samelen : next`); T only for existing variants
  (after the B pass).

The native pipeline: 9 parts, 3,500 reads — **0 differences**, 2,940 classified; 65 s in all
(passes 43 s, two replays of 5 s), peak 0.6 GB; parts strictly one at a time.

The working version: a real job = the monolith on 9 parts × 3,500 reads and on 100 Nanopore reads; the matrix of
168 comparisons (e0/e1/e3, every part order) — 0 differences; the levels are part of every Greedy check
(`tests/runtime/greedy_checks.sh`, `tests/runtime/check_resume.py`).
