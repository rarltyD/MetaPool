# global-search-greedy-frontier-v5

The versioned patchset for «Greedy: all parts (frontier)» after [v4](global-search-greedy-frontier-v4.md), with less
work per part.

- `global-search-greedy-frontier-v5.patch` — the patch of `src/kaiju.cpp` / `src/ConsumerThread.cpp` (the queue
  export `-P`), byte for byte v3's and v4's (SHA-256 `90c5ef31…`). Kaiju 1.10.3, commit
  `a36cd21d1c04d17a4f7e3744c17e8e8508e69e3b`.
- `greedy-frontier-v5/worker.cpp` — the worker. Every answer and the session ready line
  `R\tkaiju-greedy-frontier-v3-session` are v4's (v3's), byte for byte, in the same order, with the same refusals,
  messages and exit status. Two things changed:
  - **A B word's suffix is searched once.** A B request searches its whole word backward (`InitialSI` on the last
    letter, then `UpdateSI` letter by letter down to the first, stopping at the first empty interval), so its last
    step is its first letter. The words of a compact B row (`b LETTERS SUFFIX`, which `mpgreedy feed` writes one
    after another) differ only in that letter. A thread keeps the last B word's suffix (every letter after the
    first), whether its interval was still non-empty and the interval; the next B word with the same suffix starts
    from there and takes the one step of its first letter. These are v4's calls, in v4's order, on the same values:
    `UpdateSI` reads the index and changes the interval only when the new one is non-empty
    (`vendor/kaiju-1.10.3/src/bwt/bwt.c` 160–173), so the interval, and the row written from it, are v4's. A word of
    one letter and every A, T and L request are searched as in v4. On the medium fixture's recorded requests the
    FM-index steps of a B pass fall about 6-fold.
  - **The next part is read ahead.** `--session INDEX [THREADS] --prefetch NEXT`: once INDEX is loaded, the
    session's threads run and its ready line is written, a thread of its own drops INDEX's pages from the page
    cache (the load left them there and the worker holds its own copy; they are clean, nothing is written) and
    reads the file NEXT once, from start to end, into an 8 MiB buffer that goes nowhere, so that the kernel holds
    it in the page cache when the next part's worker loads it. `posix_fadvise(WILLNEED)` was not enough: on the
    WSL kernel (6.18) it cached the first 8 MiB of a 1 GiB file.
    - It reads only into free memory: when `MemFree` holds the file with 1 GiB to spare. So the read makes the
      kernel take nothing back, and no page of a worker is pushed out or swapped for it. On a server (224 GiB,
      a worker of about 112 GiB, a part file of about 87 GiB) the dropped pages of its own part are what makes
      the room.
    - It is a hint: a file it cannot open, one that is not a regular file, one the free memory would not hold,
      or a `MemFree` it cannot read, is left alone; an error ends the thread quietly; the session neither waits
      for it nor ends otherwise (the process exits as v4's does when its input ends). It starts only while
      descriptors 0–2 are open, so no file it opens can become the session's input or output.
    - A malformed command line is refused before any index is read (exit status 2).
  - `--protocol` prints `kaiju-greedy-frontier-v5`. The file mode `INDEX REQUESTS RESPONSE` answers as v4's.

Greedy by levels (`runtime/greedy_jobs.py`) gives each part's pipeline (`mpgreedy feed | kaiju-frontier --session
INDEX THREADS --prefetch NEXT | mpgreedy fold`) the part that takes its place in the window (`parallel` places on in
the pass's order; none for the last ones), and takes the parts of every other pass in the reverse order
(`pass_order`), so that a pass starts with the part the pass before ended with, while its file is still in the page
cache. The folds are joined with max / or, in any order.

The build: `scripts/build_linux_engines.py --variant greedy-frontier-v5 --build-id
1.10.3-greedy-frontier-v5-linux-ubuntu24-v1` (a new folder; existing ones are never replaced). The check:
`tests/runtime/check_frontier_v5.py` (v5 against v4 byte for byte on the recorded requests of a job at 1–16 threads
and with `--prefetch`, the cases of the suffix memory, v4's transport cases, the forms of `--prefetch`, and the page
cache after the ready line: the next file in it, the part's own file out of it, a file larger than the free memory
not read). The build passed it, and the Greedy jobs over parts with it equal plain Kaiju.
