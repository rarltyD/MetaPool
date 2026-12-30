# Updating Kaiju inside MetaPool

MetaPool runs Kaiju 1.10.3 (commit `a36cd21d1c04d17a4f7e3744c17e8e8508e69e3b`). This page says what in MetaPool is
tied to that version, how to move to a newer Kaiju without breaking the contract («the parts give the answer of the
whole index»), and keeps a log of each Kaiju release and what MetaPool decided about it. The code structure of both
is in [code_structure_kaiju.md](code_structure_kaiju.md) and [code_structure_metapool.md](code_structure_metapool.md).

## Three layers

| Layer | Where | On a Kaiju update |
|---|---|---|
| Kaiju as it is | `vendor/kaiju-<version>/`, pinned by `source-lock.json` (every file's SHA-256) | a new folder beside the old one; the old one is never edited |
| MetaPool's changes to Kaiju | `patches/kaiju/*.patch` + `.json` (SHA-256 of each base and patched file), `patches/kaiju/greedy-frontier-v*/worker.cpp` | made again against the new sources, under new names |
| MetaPool's own code | `src/metapool/`, `native/` (`mpmem`, `mpgreedy`, `mpfmi`) | unchanged unless Kaiju's search or index format changed |

«Whole index (Kaiju)» runs the **unpatched** upstream build; the patched builds are used only for search over parts,
and the databases are built with the unpatched `mkbwt`/`mkfmi`. So the original Kaiju is always available inside
MetaPool as the reference.

## What is tied to the version

The coordinators replay Kaiju's decisions exactly, so they follow its code, not only its interface:

- **Search semantics** (`native/mem_merge/mpmem.cpp`, `native/greedy/mpgreedy.cpp`, `results/greedy_replay.py`,
  `results/evalue.py`): the MEM early stop at position 1, the longest seed per query end, the substitution order, the
  caps of 20 SIs / 21 taxids, the E-value formula and constants, lazy SEG. A change in `ConsumerThread.*`,
  `Config.*`, `util.cpp` (LCA) or `bwt/bwt.c` means these must be read again and, where needed, changed.
- **Index format** (`kaiju_pins.INDEX_FORMAT` = `kaiju-native-LP64-le-v1.10.3` and
  `kaiju_pins.MEM_BUILDER_PROFILE`, checked by `database/format.py`, `database/catalog.py`, `runtime/jobs.py`,
  `runtime/wsl_worker.py`, `results/mem_replay.py`). A change in `mkbwt.c`, `mkfmi.c`, `compactfmi.c` or
  `suffixArray.c` means a new format string and a check that old indexes are refused or still read.
- **Build IDs and version checks** (`kaiju_pins.VERSION`, `COMMIT`, `SOURCE` and the build IDs, imported by
  `engines/kaiju/adapter.py` — `GREEDY_FRONTIER_BUILDS`, `MEM_V2_BUILDS`, the frontier's version check —,
  `gui/app.py` — the header badge, the preferred upstream build —, `runtime/`, `platform/wsl_client.py` and the
  scripts: `build_linux_engines.py`, `build_linux_bundle.py`, `build_linux_helpers.py`, `build_mpmem.py`,
  `build_nr_euk.py`, `build_viruses.py`, `build_windows_portable.py`, `install_wsl_worker.py`,
  `verify_source.py` and the check scripts).
- **Helper semantics** (`results/ranks.py`: `kaiju-addTaxonNames -p`, `kaiju2table`): a change in those programs.
- **Databases**: `database.json` records the Kaiju build that made the indexes (`builder`), and `methods.json` /
  `README.txt` repeat it ([database_packages.md](database_packages.md)).

The strings of the second and third points live in one module, `src/metapool/kaiju_pins.py`:
`tests/unit/test_kaiju_pins.py` pins their values and fails when code (not a docstring or a comment) writes them
again. The index format and the MEM builder profile are not derived from the version: a newer Kaiju that writes the
same index bytes keeps them, and the databases built so far stay valid. Docstrings that say «as Kaiju 1.10.3 does»
stay: they name the audited code.

## How to update

1. **Read the whole diff** of the two tags (`https://github.com/bioinformatics-centre/kaiju/compare/vA...vB.diff`)
   and classify every changed file: search, index format, helpers, database download (`kaiju-makedb`,
   `kaiju-convertNR`), messages and documents. Write the entry in the log below **before** changing anything.
2. **Decide**: does the release bring anything MetaPool needs (a fix of a search error, a format MetaPool must read)?
   If not, record «not adopted» and stop. A version bump alone is not a reason: every update costs the full checks.
3. **New sources side by side**: `vendor/kaiju-<new>/` from the official tag, a new `source-lock.json` entry checked
   against the official checkout; the old folder stays. `kaiju_pins.VERSION` and `COMMIT` then name the new sources
   (`SOURCE` follows `VERSION`).
4. **New upstream build** with a new build ID (`scripts/build_linux_engines.py --variant upstream --build-id
   <new>-upstream-…`), written into `kaiju_pins.UPSTREAM_BUILD`; existing packages are never replaced.
5. **Old monolith against new monolith** on the test sets (tiny, greedy-runtime, medium; MEM and Greedy, SE and PE):
   when the search did not change the answers must be identical; any difference is read and explained before going on.
6. **Index format**: build the same database with the old and the new `mkbwt`/`mkfmi`; identical bytes mean the old
   databases stay valid; otherwise a new format string, and old databases are refused by the new builds (or kept with
   the old runtime). A new format string goes into `kaiju_pins.INDEX_FORMAT`.
7. **Patches again**: regenerate `global-search-mem-lengths-*` and `global-search-greedy-frontier-*` against the new
   sources (new names, new `.json` pins); build the patched variants with new build IDs (`kaiju_pins.MEM_LENGTHS_BUILD`,
   `GREEDY_FRONTIER_BUILD`, `HELPERS_TOOLS`, `DBTOOLS_TOOLS`; the old IDs move to the removed builds where old jobs still
   name them); check that without the new options they behave as the new upstream.
8. **Coordinators**: if step 1 found search changes, update `mpmem`, `mpgreedy` and `greedy_replay.py` to the new
   rules, with tests for each changed rule.
9. **Full checks against the new monolith** (as before a release): `greedy_checks.sh`, `check_mpgreedy.sh`,
   `compare_modes.sh`, `check_cli.py`, `check_resume.py`, the builders' checks, `check_last_letter.py`; each keeps
   its record in a new folder.
10. **Ship it as a new runtime**: new Linux packages, a new `~/metapool-wsl-runtime-vN`. Earlier runtimes and their
    jobs keep their Kaiju; a job never continues with another engine.

## Kaiju release log

### 1.10.4 (29.10.2026) — not adopted

Read on 23.11.2026, the full diff `v1.10.3...v1.10.4`: 3 commits, 7 files, +23 −11 lines.

| File | Change |
|---|---|
| `src/kaiju.cpp`, `src/kaiju-multi.cpp` | +1 line each: the startup «Parameters» block prints `SEG low complexity filter: enabled/disabled` |
| `src/kaijux.cpp`, `src/kaijup.cpp` | +5 lines each: the same SEG line, and the output file name (or «STDOUT») |
| `src/version.hpp` | `KAIJUVERSION` "1.10.3" → "1.10.4" |
| `util/kaiju-makedb` | RVDB download `U-RVDBv29.0-prot.fasta.xz` → `U-RVDBv32.0-prot.fasta.xz` |
| `README.md` | years, database sizes of late 2024/2026 |

Not changed: `ConsumerThread.*`, `Config.*`, `util.cpp`, every file of `src/bwt/`, `kaiju2table.cpp`,
`kaiju-convertNR.cpp`. So the search, the scores, E-value, the LCA and the index format are the same as in 1.10.3.

Effect on MetaPool: none on the results. The new stderr line does not touch our patches (they change `kaiju.cpp`
lines 49–100; the new line is near 207), but the pinned SHA-256 of `kaiju.cpp` and `version.hpp` changes, so the
patches would need new pins and every build a new ID. RVDB is not among MetaPool's builders.

Decision: stay on 1.10.3. Moving to 1.10.4 would change only messages and cost the whole check
cycle. Revisit with the next Kaiju release that changes the search or fixes the last-letter error
([kaiju_last_letter_bug.md](kaiju_last_letter_bug.md)).

### 1.10.3 (17 September, per the release page) — the base of MetaPool

Release notes: «fix genome downloads from RefSeq», «add viruses to `refseq_nr` database». Audited in
[kaiju_source_audit.md](kaiju_source_audit.md).
