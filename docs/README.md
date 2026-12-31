# The documents

## Using MetaPool

| | |
|---|---|
| [requirements.md](requirements.md) | the PC, memory and disk; what to do when something goes wrong |
| [new_pc_install.md](new_pc_install.md) | installing and updating on Windows |
| [linux.md](linux.md) | MetaPool on Linux itself: installing, updating, what differs |
| [gui.md](gui.md) | the window, section by section |
| [cli.md](cli.md) | the command line |
| [trimming.md](trimming.md) | trimming the reads: adapters and poor tails, and why it comes before MetaCleaner |
| [metagenus.md](metagenus.md) | MetaGenus: bacteria (16S), fungi (ITS) and other eukaryotes (18S) in amplicon reads, step by step |
| [portable_disk.md](portable_disk.md) | moving the Linux disk with all databases between PCs |
| [read_only_disk.md](read_only_disk.md) | a full or read-only Linux disk: repairing, freeing and compacting it |

## Databases

| | |
|---|---|
| [database_packages.md](database_packages.md) | MetaPool's own type of database: what its folder holds, how it is built, the ways to get one |
| [nr_euk_build.md](nr_euk_build.md) | from NCBI: a fresh nr_euk from the BLAST volumes of nr |
| [viruses_build.md](viruses_build.md) | from NCBI: the viruses of RefSeq |
| [nr_euk_from_fmi.md](nr_euk_from_fmi.md) | from a ready Kaiju index |
| [database_sizing.md](database_sizing.md) | how many parts a database should have |
| [metagenus.md](metagenus.md#the-reference-the-db-of-metagenus) | the db of MetaGenus, which is another one: marker genes, not proteins |

## How it works

| | |
|---|---|
| [architecture.md](architecture.md) | the whole program on one page |
| [mem_v2_design.md](mem_v2_design.md) | MEM over parts |
| [greedy_frontier_v3.md](greedy_frontier_v3.md) | Greedy over parts: the questions each part answers |
| [greedy_levels_design.md](greedy_levels_design.md) | Greedy by levels, one part in memory at a time |
| [greedy_low_memory_design.md](greedy_low_memory_design.md) | the research behind it |
| [metacleaner_design.md](metacleaner_design.md) | MetaCleaner: host read removal |
| [metacleaner_reads_design.md](metacleaner_reads_design.md) | why samples are compared with controls, not subtracted |
| [amplicon_design.md](amplicon_design.md) | MetaGenus: how it works, what was chosen and why, what is checked |
| [amplicon_review.md](amplicon_review.md) | what the literature says about amplicon analysis, with sources |

## What is proven

| | |
|---|---|
| [equivalence_report.md](equivalence_report.md) | the checks against whole-index Kaiju, and what they do not prove |
| [greedy_runtime_validation.md](greedy_runtime_validation.md) | the same for Greedy jobs |
| [kaiju_and_metapool.md](kaiju_and_metapool.md) | Kaiju and MetaPool side by side: which one to take, why parts need more than a merge, where the two can differ, what MetaPool does not have |
| [kaiju_last_letter_bug.md](kaiju_last_letter_bug.md) | index lengths at which some matches come out shorter, and how the builders avoid them |
| [vsearch_merge_fault.md](vsearch_merge_fault.md) | a fault of VSEARCH 2.33.0 when it merges pairs on several threads, and why MetaGenus uses one |

## Licenses

| | |
|---|---|
| [third_party.md](third_party.md) | what the archives carry that others made: every version, its license, where its source is |

## For developers

| | |
|---|---|
| [code_structure_metapool.md](code_structure_metapool.md), [code_structure_kaiju.md](code_structure_kaiju.md) | how the code of each is built |
| [runtime_jobs.md](runtime_jobs.md) | jobs: pinning, checkpoints, resume |
| [wsl_worker_contract.md](wsl_worker_contract.md) | the window and the Linux worker |
| [linux_engines.md](linux_engines.md) | building the Kaiju packages |
| [kaiju_source_audit.md](kaiju_source_audit.md) | Kaiju's code read for the search over parts |
| [kaiju_patch_design.md](kaiju_patch_design.md) | the first design of the Kaiju patches |
| [kaiju_update.md](kaiju_update.md) | moving to a newer Kaiju |
| [windows_portable_workflow.md](windows_portable_workflow.md) | the portable Windows folder and how a release is built |

## Reading them

- **Names like `mpmem-v7` or `greedy-frontier-v7`** number the tools that search, each by itself. They are not versions of
  MetaPool.
- **`tests/runtime/…` and `tests/packaging/…`** name the check that proved a claim: the comparisons with real Kaiju, the
  release rehearsals, the window's own pictures. They run on the author's machines and are not part of this repository:
  [tests/README.md](../tests/README.md) says what they cover and where their results are written down.
