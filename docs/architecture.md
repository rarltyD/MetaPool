# MetaPool architecture

MetaPool runs Kaiju 1.10.3 (commit `a36cd21d1c04d17a4f7e3744c17e8e8508e69e3b`) over a protein database
split into parts and gives every read the answer of plain Kaiju on the whole index. The Windows side
is a Tk window (and MetaCleaner beside it); every search runs in a pinned Linux runtime inside a WSL 2
system of its own (`MetaPool-Ubuntu-24.04`, user `metapool`).

```mermaid
flowchart TD
    W["Window (gui/app.py) / command line (cli.py)"] --> C["WslJobController (platform/wsl_client.py)"]
    C -- "JSON control messages, no commands" --> K["Linux worker (runtime/wsl_worker.py)"]
    K --> J["JobController (runtime/jobs.py): pinned spec, checkpoints"]
    J --> I["Input preparation: ordinal IDs (runtime/input.py)"]
    J --> E["Kaiju builds, pinned by SHA-256 (engines/kaiju)"]
    J --> D["Database package: parts, packed proteins (database/)"]
    E --> M["MEM v2: kaiju -W -Y per part, mpmem merges"]
    E --> G["Greedy: frontier sessions per part, mpgreedy merges (or by levels)"]
    M --> R["Report: objects, taxa, ranks, Kaiju files, Krona (results/)"]
    G --> R
    R -- "verified export copy" --> W
```

## Layers

| Layer | Modules | Responsibility |
|---|---|---|
| Window | `gui/app.py`, `gui/i18n.py` + `gui/locales/`, `gui/theme.py`, `gui/samples.py`, `gui/run_log.py` | Forms, history, results, comparisons; every text through `t()` in 10 languages. Never runs Kaiju itself. |
| Trimming | `trim/`, `gui/trim_window.py` | Adapters and poor tails cut with fastp into a new folder, every read counted, `trimming.json` ([trimming.md](trimming.md)); from the window's list of samples or `metapool trim`. |
| MetaCleaner | `cleaner/` | Host databases (Bowtie2 index of a genome + PhiX), cleaning per sample, `cleaning.json`; its own window and command line. |
| MetaGenus | `genus/` | Amplicon reads of one marker: from the primers to the tables and a report ([amplicon_design.md](amplicon_design.md)); its own window, command line and references. |
| Client | `platform/wsl_client.py`, `platform/wsl.py`, `platform/wsl_installation.py` | Starts and checks the pinned worker, sends JSON requests, keeps verified local copies of results. |
| Worker | `runtime/wsl_worker.py`, `runtime/wsl_databases.py` | The only owner of Linux jobs, locks and files; checks every file of the runtime by SHA-256 before use. |
| Jobs | `runtime/jobs.py`, `runtime/mem_v2_jobs.py`, `runtime/greedy_jobs.py`, `runtime/parallel_parts.py`, `runtime/helpers.py`, `runtime/final_tables.py`, `runtime/selection.py`, `runtime/resources.py` | A job pins its build, database, inputs and settings; every part is searched; checkpoints let a stopped job resume without repeating finished parts. |
| Engines | `engines/kaiju/registry.py`, `adapter.py`, `output.py` | Versioned Kaiju builds, their real CLI checked against the manifest, strict parsing of `kaiju -v` output. |
| Merging | `native/mem_merge/mpmem.cpp`, `native/greedy/mpgreedy.cpp`, `results/greedy_replay.py` (Python reference), `results/greedy_levels.py`, `results/packed_reference.py` | Combine the per-part answers into the whole-index answer (MEM v2, Greedy all parts, Greedy by levels). |
| Databases | `database/manager.py`, `lean_build.py`, `catalog.py`, `methods.py`, `sizing.py`, `genbank_proteins.py` | One disk-saving build (Kaiju's prepared FASTA only), parts by the smallest-residue-total rule, packed proteins in 13 bits, catalogue and method per database. |
| Results | `results/report.py`, `ranks.py`, `groups.py`, `kaiju_outputs.py`, `batch.py`, `compare.py`, `compare_kaiju.py`, `krona_note.py`, `folder.py` | Disk-backed report (read pairs are one object), rank tables, Kaiju's own files and Krona, batches, comparisons with control samples and with another `kaiju.out`. |

## Searching over parts

- **MEM v2** ([design](mem_v2_design.md)): one pass per part (`kaiju -W -Y`, patch `global-search-mem-lengths-v4`).
  Every part gives its longest match length at every fragment end and lists its own longest matches; `mpmem` keeps
  the longest over all parts and replays Kaiju's decisions; Kaiju's own LCA rule then gives the taxon.
- **Greedy** ([the protocol](greedy_frontier_v3.md), [levels](greedy_levels_design.md)): the patched worker
  (`global-search-greedy-frontier-v7`) answers interval requests per part over a session, in several threads;
  `mpgreedy` reproduces Kaiju's Greedy search over all parts at once. When the parts do not fit in the RAM limit,
  Greedy by levels loads one part at a time with a cut-off frozen at a proven lower bound.
- **Monolithic** (one part): plain Kaiju on the whole index.
- The Python Greedy (`results/greedy_replay.py`) is the reference the C++ coordinator is checked against.

## Jobs, limits and resume

A job is immutable once created: build, database, inputs and settings are pinned by SHA-256, and resuming
after any of them changed is refused. The RAM limit refuses a job up front (with the GiB it needs); it
never drops candidates, matches or reads. Each finished part (or pass, or Greedy chunk) is certified by a
checkpoint; a resumed job does not repeat it. Results are published by one rename after every part and
the report are complete.

## Databases

A database package (`database.json`) lists its parts with their indexes (`.fmi`), the taxonomy
(`nodes.dmp`, `names.dmp`) and the packed proteins (`proteins/`, three residues per 13 bits) that MEM v2
and Greedy read. There is one build, the disk-saving one: the split writes only the packed
proteins, and each part's FASTA is written again from them, checked by SHA-256, only while its index is
built. See [database_packages.md](database_packages.md).

## What is verified

Every change to searching is checked against plain Kaiju read by read (status, taxid, score or length):
the Greedy matrix of all part orders and profiles, E-value boundaries, MEM over parts, stop and resume,
the command line, MetaCleaner then MetaPool. [equivalence_report.md](equivalence_report.md) says what was run,
what it showed and what is not proven.
