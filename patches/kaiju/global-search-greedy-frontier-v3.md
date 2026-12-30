# global-search-greedy-frontier-v3

The versioned patchset for «Greedy: all parts (frontier)». The later ones speak its protocol; the next,
[global-search-greedy-frontier-v4](global-search-greedy-frontier-v4.md), answers with the same bytes in several
threads.

- `global-search-greedy-frontier-v3.patch` — the patch of `src/kaiju.cpp` / `src/ConsumerThread.cpp` (the queue
  export `-P`; SHA-256 `90c5ef31…`). Kaiju 1.10.3, commit
  `a36cd21d1c04d17a4f7e3744c17e8e8508e69e3b`.
- `greedy-frontier-v3/worker.cpp` — the worker, with this answer content:
  - **A/B/T** — `E` lines (the same search code), **without** `S` lines (match places). The coordinator needs
    only the interval lengths for its decisions, and for B whether the interval is non-empty (`stop > begin`).
  - **L** `L\tid\tWORD\tSKIP\tCOUNT` — an exact search of the whole word (as B) and one page of its places: the
    ranks `[begin+SKIP, min(stop, begin+SKIP+COUNT))` in the part's suffix-array order, one `S` line
    each. `1 ≤ COUNT ≤ 65536`.
  - **N/V** — a finished object acknowledged, and the E-value test; numbers with `setprecision(17)`.
- Transport: `--session INDEX.fmi` (ready line `R\tkaiju-greedy-frontier-v3-session`) and the file mode
  `INDEX REQUESTS RESPONSE`. `--protocol` prints `kaiju-greedy-frontier-v3`.

The build: `scripts/build_linux_engines.py --variant greedy-frontier-v3 --build-id
1.10.3-greedy-frontier-v3-linux-ubuntu24-v1` (a new folder; existing ones are never replaced). The coordinator
(`native/greedy/mpgreedy.cpp`; its Python reference `results/greedy_replay.py`, `listed_taxa`) asks for L only for
the final matches after the E-value is accepted and merges the parts in the global suffix order.

Checks and measurements: [docs/greedy_frontier_v3.md](../../docs/greedy_frontier_v3.md).
