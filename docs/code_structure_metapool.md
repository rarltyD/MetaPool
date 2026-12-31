# MetaPool: how the code is built

A map of MetaPool's code: what each part does and how the parts talk. MetaPool runs unchanged Kaiju 1.10.3
([code_structure_kaiju.md](code_structure_kaiju.md)) over a protein database split into parts, with the same answer
as whole-index Kaiju; the two side by side: [kaiju_and_metapool.md](kaiju_and_metapool.md). The architecture in
prose is [architecture.md](architecture.md). Line counts are rounded, as of December 2026.

## At a glance

| | |
|---|---|
| Languages | Python 3.12 (standard library only: Tkinter, sqlite3, subprocess, threading…), C++17/20 (coordinators), a small Kaiju patch (C++) |
| Own code | Python: ~35,900 lines in `src/metapool/` (+ ~10,300 lines of window translations); C++: ~4,800 lines in `native/` + the Kaiju patches and the frontier worker; scripts: ~10,200 lines in `scripts/`; unit tests: ~28,600 lines |
| Runtime dependencies | none from PyPI (`dependencies = []`); in Linux: pinned Kaiju builds, `mpmem`, `mpgreedy`, `mpfmi`, `mppack`, KronaTools 2.8.1, Bowtie2 2.5.5 (MetaCleaner), VSEARCH 2.33.0, cutadapt 5.2 and ITSx 1.1.3 with HMMER 3.4 (MetaGenus), fastp 1.4.0 (trimming) — all shipped as pinned packages |
| Platforms | Windows 10/11: the windows on Windows, every computation in a separate WSL 2 system `MetaPool-Ubuntu-24.04` (user `metapool`); or Linux itself, windows and all ([linux.md](linux.md)) |
| Tests | over 1,400 unit tests (`tests/unit/`, CI on Windows: `.github/workflows/unit-tests.yml`); checks against monolithic Kaiju in WSL (`tests/runtime/`) before every release |
| Licence | GPL-3.0-or-later (as Kaiju) |

## Two halves and a protocol

```text
 Windows                                         Linux (WSL 2, pinned runtime ~/metapool-wsl-runtime-vN)
 ┌──────────────────────────────┐   JSON Lines   ┌─────────────────────────────────────────────────┐
 │ gui/app.py  (Tk window)      │  over wsl.exe  │ runtime/wsl_worker.py  (one process per window) │
 │ cleaner/gui.py (MetaCleaner) │◄──────────────►│   JobController (runtime/jobs.py)               │
 │ platform/wsl_client.py       │  stdin/stdout  │    ├─ monolithic: kaiju on one part             │
 │   verified result bundles    │                │    ├─ mem_replay: mem_v2_jobs → kaiju -W/-Q,    │
 │   → results folder, report   │                │    │              mpmem fold/decide/collect     │
 └──────────────────────────────┘                │    └─ greedy_replay: greedy_jobs → kaiju -P,    │
                                                 │                   mpgreedy + kaiju-frontier/part│
  MetaPool-cli.cmd ─► wsl ─► cli.py ────────────►│   databases (database/), reports (results/)     │
                                                 └─────────────────────────────────────────────────┘
```

The window never runs Kaiju; the worker owns every Linux process, lock, checkpoint and database. Windows receives
bounded JSON messages and verified result bundles ([wsl_worker_contract.md](wsl_worker_contract.md)).

## Package map (`src/metapool/`)

| Package | Lines | What it does |
|---|---:|---|
| `gui/` | ~7,500 | the window: `app.py` (sections, dialogs, background threads, ~3,400 lines), `i18n.py` + `locales/` (10 languages, English keys), the frame of the three programs — `shell.py` (the menu, the pages, the bar), `smooth.py` (everything is drawn out of sight and shown whole), `start.py`, `program.py` —, the look — `theme.py` (light and dark), `drawing.py` (shapes and icons drawn in code), `widgets.py` (blocks, «?» hints, wrapping rows, tables) —, `turn_queue.py` + `turn_runner.py` (samples in turns that fit the disk), `debug_window.py`, `icon.py`, `samples.py`, `run_log.py` |
| `platform/` | ~4,000 | `wsl_client.py` (the window's client of the worker: framing, cancellation, verified export), `native.py` (what differs on a computer that runs Linux itself), `wsl.py` (WSL inventory), `wsl_installation.py`, `compact.py` (the Linux disk compacted), `unfinished.py` (copies of results a killed window left half-made), `process.py` (process groups, the RAM limit on RssAnon + RssShmem) |
| `runtime/` | ~8,000 | `wsl_worker.py` (the JSON protocol server), `jobs.py` (`JobController`: pinning, modes, publication), `mem_v2_jobs.py`, `greedy_jobs.py`, `levels_room.py` (the forecast of what a group of Greedy by levels will still write, and the cut to its first chunks), `parallel_parts.py` (several parts at once, merged in order), `helpers.py` (Python work in processes of its own: the chunks of Greedy by levels, the final tables), `final_tables.py` (the reports and Kaiju's own files of a finished search, several at a time), `read_ahead.py` (MEM reads the next part into free memory while a part is searched; an engine that reads its index in place keeps its own part's pages, `FinishedParts` drops a finished part's when the database does not fit in memory, and `drop_released` drops again while a short session's mapping outlives it), `input.py` (ordinal IDs for reads and pairs), `store.py` (atomic records, locks), `resources.py` (time and memory per stage), `selection.py` (which build a job gets), `turns.py` (samples in turns that fit the disk), `cleanup.py` (what analyses leave on the Linux disk), `wsl_databases.py` |
| `results/` | ~7,000 | `greedy_replay.py` (the Python Greedy coordinator, the reference), `greedy_native.py` (drives `mpgreedy`), `greedy_levels.py` (Greedy by levels when the parts do not fit the limit), `packed_reference.py` + `residue_codec.py` (proteins three letters per 13 bits), `report.py`, `ranks.py`, `groups.py`, `kaiju_outputs.py` (`kaiju.out`, names, `kaiju2table` per rank, Krona), `batch.py` (a batch of samples split back), `compare_kaiju.py` (against another `kaiju.out`), `compare.py`, `compare_report.py`, `compare_tree.py`, `compare_chart.py` (samples against each other and against controls), `look.py` (the colours of the HTML pages), `reducer.py` (validates and writes a monolithic job's output), `taxonomy*.py`, `evalue.py`, `folder.py`, `krona_note.py` |
| `database/` | ~1,900 | `lean_build.py` (the disk-saving build: split, `mkbwt`/`mkfmi` part by part, packed proteins), `manager.py` (packages, validation of prepared records), `catalog.py`, `methods.py` (which method a database is for), `sizing.py` (parts from the PC's memory), `genbank_proteins.py` (RefSeq viral → proteins, `kaiju-gbk2faa` rules) |
| `engines/kaiju/` | ~850 | `registry.py` (engine packages pinned by SHA-256), `adapter.py` (the only place that builds Kaiju command lines; inspects the real CLI), `output.py` (strict `kaiju.out` parsing), `install.py` |
| `cleaner/` | ~1,700 | MetaCleaner: `host.py` (Bowtie2 host index from a genome FASTA, sequence classes, PhiX), `clean.py` (Bowtie2 on a sample; a pair goes if a mate aligns), `reads.py` (records with their exact bytes), `cli.py`, `gui.py`, `provenance.py` (`cleaning.json`, recognised by MetaPool) |
| `trim/` | ~900 | `metapool trim`: `reads.py` (every file read to its last byte, beside fastp), `trim.py` (what fastp is told, its numbers against those of the files), `report.py`, `provenance.py` (`trimming.json`, recognised by the analyses), `cli.py`; its dialog is `gui/trim_window.py` ([trimming.md](trimming.md)) |
| `genus/` | ~4,900 | MetaGenus: `genes.py` (what differs between the 16S, the ITS and the 18S), `route.py` (cutadapt, then the steps of VSEARCH and ITSx, as `commands.sh` says them), `reference.py` (SILVA, GTDB, Greengenes2, UNITE or PR2 prepared, and cut for the primers), `analysis.py` (the checks before, the run, publishing), `tables.py`, `diversity.py`, `report.py`, `samples.py`, `primers.py`, `cli.py`, `gui.py` ([amplicon_design.md](amplicon_design.md)) |
| `core/` | ~250 | `files.py` (atomic publication, lock retries), `winpaths.py` (extended Windows paths), `words.py` (a text said later in the reader's language), `models.py` |
| `cli.py` | ~640 | the command line `metapool info / databases / run / runs / resume / export / compare / trim` |

## Native code (`native/`, `patches/kaiju/`)

| Tool | Lines | Role |
|---|---:|---|
| `native/mem_merge/mpmem.cpp` (C++17) | 1,061 | the MEM v2 coordinator: `fold` (running maximum of pass-1 lengths), `decide` (replays `classify_length`/`greedyExact`, writes pass-2 requests), `collect` (merges occurrences in global suffix order, ≤ 21 taxa), `answer` (Kaiju-format lines); `single-fold`/`single-decide`, the single pass (each part's own longest matches, kept for the parts that reach the best); also `pack`, `accfilter` (database builds) |
| `native/greedy/mpgreedy.cpp` (C++20) | 2,311 | the Greedy coordinator: a C++ port of `greedy_replay.py`; one `kaiju-frontier --session` per part, requests pipelined to all parts (a candidate's substitution checks in one batch), the same queue, seed, variant and scoring decisions; `prepare` writes a chunk's input from Kaiju's `-P` rows, the bytes `prepare_greedy` + `write_input` write; the level tables of the planner and the oracle replay are one open-addressing table (`LevelTable`) |
| `native/pack/mppack.cpp` (C++17) + `native/common/sha256.hpp` | 662 + 117 | the packed proteins of the disk-saving build: `split`, `fasta`, `restore`, the Python's files byte for byte (`database/native_pack.py`) |
| `native/fmi_extract/mpfmi.cpp` (C++17) | 456 | proteins back out of a ready Kaiju `.fmi` (`info`, `extract`, `sample`, `selftest`) |
| `native/launcher/launcher.cs` (C#) | 83 | `MetaPool.exe`, `MetaCleaner.exe` and `MetaGenus.exe` of the Windows folder: they start its own Python with the folder check, nothing else; `scripts/windows_launchers.py` compiles them with the C# compiler of Windows |
| `native/common/packed_residues.hpp` | 220 | the 13-bit protein code shared by `mpmem` and `mpgreedy`, and how they read a mapped pack from the disk (`PackReads`) |
| `patches/kaiju/global-search-mem-lengths-v1.patch` | 194 | Kaiju options `-W` (pass 1: match lengths at fragment ends) and `-Q` (pass 2: first occurrences of each taxon) |
| `patches/kaiju/global-search-greedy-frontier-v3.patch` + `greedy-frontier-v3/worker.cpp` | 96 + 181 | `-P` (export the prepared fragment queue) and the per-part frontier worker answering A/B/T/L requests |
| `patches/kaiju/global-search-greedy-frontier-v4.patch` + `greedy-frontier-v4/worker.cpp` | 96 + 550 | the same patch; the worker answers the requests already waiting as one batch in several threads, written in request order (v3's answers byte for byte) |
| `patches/kaiju/global-search-greedy-frontier-v5.patch` + `greedy-frontier-v5/worker.cpp` | 96 + 683 | the same patch; v4's worker that searches the suffix shared by consecutive B words once and reads the next part into the free memory's page cache (`--prefetch`; v4's answers byte for byte) |
| `patches/kaiju/global-search-{mem-lengths-v3,greedy-frontier-v6}.patch` + `greedy-frontier-v6/worker.cpp` | generated | v2's and v5's patches with Kaiju's `readIndexes` reading each part's `.fmi` in place (mmap, populated once; `scripts/generate_zero_copy_patch.py` writes them from the untouched sources) |
| `patches/kaiju/global-search-{mem-lengths-v4,greedy-frontier-v7}.patch` + `greedy-frontier-v7/worker.cpp` | generated | the ones in use: v3 and v6 whose `get_suffix` walks past the last suffix-array checkpoint, which `kaiju-mkbwt` counts out of an index whose protein count is a multiple of 32 |

The patches change `src/kaiju.cpp` and `src/ConsumerThread.cpp`, and from `mem-lengths-v3` and frontier v6 on the index reader in `src/bwt`; without the new
options the patched builds behave as upstream (those in use but for the last checkpoint of an index, above). All builds are pinned by SHA-256 and inspected by their real CLI before use
([linux_engines.md](linux_engines.md)).

## How a job runs

1. **Prepare** (`runtime/input.py`): read FASTA/FASTQ (gzip by content), give each read or pair an ordinal, keep the
   original names in `reads.jsonl`; refuse inconsistent pairs.
2. **Pin** (`runtime/jobs.py`): the manifest fixes inputs, database, taxonomy, engine, runtime and parameters with
   SHA-256; resume re-checks all of it.
3. **Search every part**:
   - *monolithic*: `kaiju` on the single index;
   - *MEM v2*: one pass per part, `kaiju -W -Y` → `mpmem single-fold`, then `mpmem single-decide` →
     `mpmem answer`; with an older engine or mpmem the two passes: pass 1 `kaiju -W` per part → `mpmem fold`;
     `mpmem decide`; pass 2 `kaiju -Q` per part → `mpmem collect` → `mpmem answer`; several parts at once within
     the RAM limit (`parallel_parts.py`); while a part is searched the next one is read into free memory
     (`read_ahead.py`); each part's index is read in place (from MEM v3 on);
   - *Greedy*: `kaiju -P` prepares chunks of reads (`mpgreedy prepare` turns its rows into the chunk's input; by levels several chunks at once, `helpers.py`); `mpgreedy` asks every part's frontier worker, in parallel; when
     the parts do not fit the limit, `greedy_levels.py` loads them one per pass (each part's
     index is read in place, from frontier v6 on).
4. **Checkpoint** each finished part pass or Greedy chunk; a stop keeps them; resume continues.
5. **Publish** atomically: classification, reports, rank tables, Krona (`final_tables.py`), `resources.json`, a completion certificate.
6. **Deliver** to Windows: the worker copies the bundle into the window's registered cache; the client re-checks every
   file before the window shows the result and saves the results folder and `run_log.txt`.

## Databases

- Input: Kaiju's prepared protein FASTA (`>accession_taxid`), `nodes.dmp`, optional `names.dmp`; or NCBI nr BLAST
  volumes (`scripts/build_nr_euk.py`), RefSeq viral genomes (`scripts/build_viruses.py`), a ready Kaiju `.fmi`
  (`scripts/nr_euk_from_fmi.py`, `scripts/import_kaiju_index.py`).
- Output: a database folder with `database.json`, `methods.json`, one `.fmi` per part (stock `mkbwt` without `-s`,
  every record kept, whole records only) and `proteins/` — the packed proteins with their global ordinal, taxid and
  length, used by both coordinators. The number of parts follows the memory of the PC that searches
  ([database_packages.md](database_packages.md), [database_sizing.md](database_sizing.md)).

## Interfaces

- **The window** (`MetaPool.exe`, which starts `MetaPool.pyw`): samples, settings, databases, jobs, results, comparisons ([gui.md](gui.md)).
- **The command line** (`MetaPool-cli.cmd`, `scripts/metapool`): the same jobs without the window ([cli.md](cli.md)).
- **MetaCleaner** (`MetaCleaner.exe`, `MetaCleaner-cli.cmd`): host read removal before MetaPool
  ([metacleaner_design.md](metacleaner_design.md)).
- **Files**: the results folder holds Kaiju's own formats (`kaiju.out`, `kaiju2table` tables, Krona), so other tools
  read them as Kaiju output.

## Delivery

- `scripts/build_windows_portable.py`: the Windows folder and ZIP with its own Python and Tk, every file pinned in
  `portable-manifest.json` and checked at each start ([windows_portable_workflow.md](windows_portable_workflow.md)).
- `scripts/install_new_pc.py`: the offline installer of the WSL system and runtime (`--update`, `--attach`,
  `--detach`) ([new_pc_install.md](new_pc_install.md), [portable_disk.md](portable_disk.md)).
- `scripts/build_linux_bundle.py`, `build_linux_engines.py`, `build_mpmem.py`, `build_bowtie2.py`,
  `install_krona_tools.py`: the pinned Linux packages.

## Tests and checks

| Layer | Where | What |
|---|---|---|
| Unit | `tests/unit/` | parsing, pinning, checkpoints, the protocol, the window on real Tk in a hidden window, translations, the packaging rules; Linux parts with fakes |
| Against the monolith | `tests/runtime/` in WSL | the Greedy matrix and E-value boundaries, MEM over parts, `mpgreedy` vs Python, resume, the command line, database builders, MetaCleaner ([equivalence_report.md](equivalence_report.md)) |
| Packaging | `tests/packaging/` | the portable folder, update and disk-move rehearsals, window pictures |
| Records | not in this repository | every check run writes its summary to a new folder; an older record is never overwritten |

## Design rules visible in the code

- **The monolith is the reference.** The search semantics of stock Kaiju are replayed, never «improved»; the
  coordinators keep its early stops, caps and E-value arithmetic.
- **Every part, always.** No routing, no top-K, no stop after the first part; a missing or failed part is an error,
  never an empty answer.
- **Limits refuse, never drop.** A memory, size or protocol limit stops a job with a reason; candidates, occurrences
  and reads are never cut.
- **Pin everything.** Inputs, databases, engines, tools and runtimes by SHA-256; a mismatch refuses instead of
  substituting.
- **All or nothing publication**, resumable from checkpoints.
- **English in code, translations as data** (`t("…")` keys, `gui/locales/`).
