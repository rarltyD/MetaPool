# global-search-greedy-frontier-v4

The versioned patchset for «Greedy: all parts (frontier)» after [v3](global-search-greedy-frontier-v3.md), with a
faster worker.

- `global-search-greedy-frontier-v4.patch` — the patch of `src/kaiju.cpp` / `src/ConsumerThread.cpp` (the queue
  export `-P`), byte for byte v3's (SHA-256 `90c5ef31…`). Kaiju 1.10.3, commit
  `a36cd21d1c04d17a4f7e3744c17e8e8508e69e3b`.
- `greedy-frontier-v4/worker.cpp` — the worker. Every answer (A/B/T `E` lines, L `S` lines, N/V, the E-value
  precision, the error messages) and the session ready line `R\tkaiju-greedy-frontier-v3-session` are v3's, byte
  for byte. What changed is the transport:
  - `--session INDEX.fmi [THREADS]` takes the requests already waiting as one batch (at most 16,384 requests,
    4 MiB of them, 256 KiB of A requests or 32 L requests; a request is always taken whole), answers it in
    THREADS threads (1 when not given) and hands the answers, in request order, to a writer thread. v3 wrote
    and flushed every answer on its own. A batch never waits for a request that has not come, so a caller that
    waits for each answer (the lockstep coordinator, the Python session) is served as before.
  - A request v3 refuses ends the session as in v3: the answers of the requests before it are written, its
    message goes to stderr, exit status 2. An input that cannot be read is an error ("Request stream failed")
    after the answers of the whole requests read before it; v3 took it for the end of the input.
  - The threads share the one loaded index. The search functions only read it: `InitialSI`; `UpdateSI` into the
    caller's interval (`newsi` NULL); `get_suffix`; `FMindex`/`FMindexCurrent` read the BWT, its checkpoints and
    the letter codes `read_fmi` fills once — as Kaiju's own consumer threads share it.
  - The file mode `INDEX REQUESTS RESPONSE` answers as v3's. `--protocol` prints `kaiju-greedy-frontier-v4`.

Greedy by levels gives each part's pipeline (`mpgreedy feed | kaiju-frontier --session INDEX THREADS | mpgreedy
fold`) the part's share of the job's threads (`runtime/parallel_parts.thread_shares`); with v3 every part ran in
one thread.

The build: `scripts/build_linux_engines.py --variant greedy-frontier-v4 --build-id
1.10.3-greedy-frontier-v4-linux-ubuntu24-v1` (a new folder; existing ones are never replaced).
