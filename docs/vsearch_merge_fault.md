# VSEARCH 2.33.0: merging on several threads can lose and mix pairs

Found on 23.12.2026 while the route of MetaGenus was checked ([amplicon_design.md](amplicon_design.md), §3.2).

**What happens.** `vsearch --fastq_mergepairs` with `--threads 5` or more (3 or more when an input is compressed) now and
then puts reverse reads beside the wrong forward ones. Most of those pairs are then not merged and are lost; some are merged,
and make a sequence out of two different molecules. Usually the exit code is 0 and nothing is said; sometimes the
program crashes.

**What to do.** Give `--fastq_mergepairs` **`--threads 1`** and run several samples at once. The fault is in code that is not
used below 5 threads (3 for compressed input), and 97,747 pairs take 0.9 seconds of CPU, so nothing is lost by it. Without
`--threads` VSEARCH takes every core, so the option must be there.

**Whom it concerns.** Anybody who runs 2.33.0 (16.12.2026) by hand on a PC with 5 cores or more. The code is new in
2.33.0: its release notes say that this command now reads its two files at the same time, and that "the results are unchanged".
It is not a fault of this project's build: a build with the authors' own flags does the same.

## How often

Six invented samples of 13,754–22,183 pairs, ten runs each, compared with the answer of one thread (60 runs per cell; 23.12.2026,
WSL 2 on a laptop with 16 threads). «Wrong» is a wrong answer with exit code 0.

| Build | plain files, 2 and 4 threads | plain, 5 threads | plain, 8 | plain, 16 | `.gz`, 2, 3, 4, 8, 16 |
|---|---|---|---|---|---|
| this project's package | 0 of 120 | **39 wrong** | 2 wrong | 2 wrong | 0 of 300 |
| the authors' own flags | 0 of 120 | **27 wrong, 1 crash** | **15 wrong, 2 crashes** | 0 | 0 of 300 |
| repaired (below) | 0 of 120 | 0 | 0 | 0 | 0 of 300 |

The worst run lost 3,091 of the 16,619 pairs that should have merged. Compressed input goes wrong too, but needs a slower
forward file than a disk gives: with the forward reads coming through a pipe with short pauses
(as in the draft below) 8 threads were wrong in 3 runs of 10 with the package and in 7 of 10 with the authors' own flags; 3 threads in
0 of 20 there, and in 1 of 8 in another run.

How often it happens depends on the PC, the load and the files; that it did not happen in ten runs proves nothing. One run
each under ThreadSanitizer on 1, 4 and 5 threads reported nothing, which for the same reason says nothing.

## Why

`src/commands/fastq_mergepairs.cpp`. Pairs are read in chunks of 500 into a ring of `2 × --threads` chunks. From 5 threads on
(3 for compressed input) a thread of its own reads the reverse file ahead: `read_reverse_ahead()` waits for a chunk that is
`State::empty` and not `reverse_ready` (lines 780–781), fills in its reverse reads and sets `reverse_ready`.

`read_chunk_concurrently()` reads the forward reads of a chunk, waits for `reverse_ready`, **sets it back to `false` (line 842) and
lets the lock go, while the chunk is still `empty`**. The chunk becomes `State::filled` only later, in `chunk_perform_read()`
(line 934). In between it looks to the reverse reader like a chunk that has been written out and wants new reads. If that reader is
a whole ring ahead, this is the very chunk it is waiting for: it reads the next 500 reverse records over the ones just being paired.

So a wrong run is wrong by chunks of 500: in the short example 19,499 or 18,999 pairs instead of 19,999 (once 19,007: eight pairs
of a spoiled chunk were still merged). The comment at line 840 says that the reverse reader skips the chunk "until it has been
written and emptied again", which is what the change below makes true.

## A change that repairs it

Reset the flag under the lock in which the chunk becomes `filled`:

```diff
@@ read_chunk_concurrently
       lock.unlock();
       return -1;
     }
-  /* reset here, while the chunk is still empty: the reverse reader skips it
-     until it has been written and emptied again */
-  chunk.reverse_ready = false;
   auto const rev_count = chunk.reverse_count;
   lock.unlock();
@@ chunk_perform_read
       if (r > 0)
         {
           state.chunks[static_cast<std::size_t>(state.chunk_read_next)].state = State::filled;
+          state.chunks[static_cast<std::size_t>(state.chunk_read_next)].reverse_ready = false;
           state.chunk_read_next = (state.chunk_read_next + 1) % state.chunk_count;
         }
```

With it no run was wrong: 536 runs on thread counts that use this code (420 from files, 56 with a slow forward file, 60 of the
short example). **The package is built from the authors' source without it**: one thread avoids the fault, and a program changed by
us would no longer be the VSEARCH that a paper cites.

The commands of the draft below were run exactly as they stand there, with three builds.

## Do the authors know

On 23.12.2026 none of the 25 newest issues of [torognes/vsearch](https://github.com/torognes/vsearch) spoke of it, and the
repository had no commit newer than the release. It has not been reported to them yet. When a newer VSEARCH is pinned, run `tests/runtime/check_vsearch_route.py` with it: its measure
`merging_on_several_threads` tells whether the fault is gone.

## Draft of a report (not sent)

> **`--fastq_mergepairs` in 2.33.0 loses and mis-pairs reads with `--threads` ≥ 5 (≥ 3 for compressed input), exit code 0**
>
> With 2.33.0, `--fastq_mergepairs` on 5 threads or more sometimes merges fewer pairs than on one thread, and merges some forward reads
> with a reverse read of another pair. The exit code is usually 0; now and then the program aborts (`malloc(): mismatching
> next->prev_size`) or gets a segmentation fault. 1 to 4 threads (1 and 2 for compressed input) were always right.
>
> To reproduce (the pauses in the forward input let the reverse reader get a whole ring ahead; from plain files on a disk the same
> happens less often):
>
> ```bash
> python3 - <<'PY'
> import random
> r = random.Random(1); c = str.maketrans("ACGT", "TGCA")
> with open("R1.fq", "w") as a, open("R2.fq", "w") as b:
>     for i in range(20000):
>         s = "".join(r.choices("ACGT", k=400))
>         a.write(f"@p{i}\n{s[:250]}\n+\n{'I' * 250}\n")
>         b.write(f"@p{i}\n{s[::-1].translate(c)[:250]}\n+\n{'I' * 250}\n")
> PY
> for threads in 1 4 5 8; do for run in $(seq 10); do
>   awk '{print} NR % 2000 == 0 {fflush(); system("sleep 0.002")}' R1.fq |
>     vsearch --fastq_mergepairs - --reverse R2.fq --threads $threads --fastqout - 2> /dev/null | grep -c '^@p'
> done | sort | uniq -c | sed "s/^/$threads threads: /"; done
> ```
>
> Every run should say 19999 (one of the 20000 pairs is not merged on one thread either). Here (Ubuntu 24.04 under WSL 2, x86_64, 16 threads, g++ 13.3, a plain `make`) 4 runs of 10
> on 5 threads and 2 of 10 on 8 threads gave 19499 or 18999: one or two chunks of 500 pairs gone. The number changes from try to try.
>
> The cause seems to be in `read_chunk_concurrently()`: it resets `chunk.reverse_ready` and releases the lock while the chunk's state is still
> `empty`. Until `chunk_perform_read()` sets `filled`, the chunk satisfies the condition `read_reverse_ahead()` waits for, and when the reverse
> reader is a whole ring ahead it overwrites the chunk's reverse records. Resetting the flag where the state becomes `filled`, under the same
> lock, repairs it here: no wrong run in 536 on thread counts that use this code.
