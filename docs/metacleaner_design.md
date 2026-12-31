# MetaCleaner — design

MetaCleaner removes host DNA (bee, fish…) from metagenomic reads **before** Kaiju. It is a separate program
beside MetaPool: its own icon, window and command line. It is installed by the same ZIP and works in the same
Linux system (WSL).

![The MetaCleaner window; the samples and numbers are made up](pictures/metacleaner.png)

The name **«MetaCleaner» is never translated**, like «MetaPool».

## Why before Kaiju, and why separately

- nr_euk has no animals and land plants (Metazoa, Viridiplantae) [2]. Kaiju does not assign bee or fish reads to
  the host: they stay «unclassified» or go to similar fungi and protists. A filter «remove the host after Kaiju»
  would remove nothing. Cleaning is possible only at the DNA level, before the search.
- The host can be 13 % (bee hindgut) … 95–99 % (salmon gut, trout mucus) [37–41]. At 95–99 % cleaning removes
  most of Kaiju's work.
- **MetaPool's contract does not change.** MetaCleaner writes ordinary FASTQ. MetaPool searches it like any
  other reads, and «MetaPool = plain Kaiju» is checked on the same cleaned files. Removing reads is a deliberate
  action of MetaCleaner, with its own record. The rule «limits never drop reads» remains a rule of the search.

## What it does

Only the host and only **Bowtie2**: no second engine (Deacon), no masking of the
reference. Trimming is a step of its own, in MetaPool, and it comes first: Bowtie2 aligns whole reads here, so a host's read with an
adapter or a poor tail at its end does not match and stays. Of 1,500 made pairs of a host, three fragments of ten shorter than the read, none was left when
they were trimmed before the cleaning, and 274 when they were trimmed after it ([trimming.md](trimming.md)). The environment (fish and water) is not subtracted by reads: see
[metacleaner_reads_design.md](metacleaner_reads_design.md) — MetaPool compares profiles instead.

### Cleaning one sample

```
bowtie2-align-s --end-to-end --sensitive -k 1 --reorder --seed 0 --no-hd -p <threads> \
    -x <host index> --tab5 -          (records on stdin, SAM on stdout)
  → MetaCleaner checks the SAM against the input files record by record
  → <label>_R1.clean.fq.gz, <label>_R2.clean.fq.gz + cleaning.json
```

- **End-to-end, `--sensitive`, `-k 1`** — as in Hostile [13, 14]. Local mode gives 42 times more false removals
  [14] and is not used.
- **The pair rule is strict:** a pair goes if **at least one** mate aligns. Hostile, KneadData (`strict`) and
  Kraken2 `--paired` do the same [13, 21, 22]. Mates are aligned as single reads (`r<N>a`, `r<N>b`): Bowtie2's
  paired mode missed host mates with an unusual insert size (27 of 100 in the first check); `--un-conc` is not
  used for the same reason [18, 20].
- **Reads shorter than 30 letters** are sent as «N» and are never removed on their own (a 2-letter read once
  aligned to the bee).
- **No samtools, no rebuilding FASTQ.** With `--reorder` the SAM order equals the input order, so MetaCleaner
  reads the SAM and the original records side by side. The output holds **the same bytes** of the original records
  that stay: headers, comments and qualities do not change. The check is simple: a cleaned file is a subsequence
  of the input's records. The record names of the SAM and the input are compared too: on a mismatch MetaCleaner
  stops and publishes nothing.
- It works on FASTA (no qualities) and on `.gz`. Bowtie2 runs as a **separate process**: so GPL-3.0 Bowtie2
  stays a separate program beside MetaCleaner [72].
- Host reads are not saved by default. They can be switched on: they help to check the host in a sample, but
  take space.

### The host database

Built from an assembly FASTA the user gives (MetaCleaner downloads nothing by itself).

1. The user gives the FASTA, the organism and the assembly accession.version (for example `GCF_003254395.2` —
   Amel_HAv3.1, the honey bee, 225 Mbp [27]).
2. MetaCleaner computes its SHA-256 and shows a summary by headers: chromosomes, mitochondrion (MT), unplaced
   contigs, letters in all.
3. By default it keeps **the chromosomes and MT**. Unplaced contigs — by a tick box: they contain bacterial DNA
   and remove real microbes [33, 34].
4. **No MT — a warning:** for many fish the MT is only in RefSeq (GCF) [28]. Otherwise the host's
   mitochondrial reads would stay «microbial».
5. **PhiX** is added by default (the Illumina control; otherwise Kaiju assigns it to phages). Its sequence
   (NC_001422.1, 5,386 bp) is part of the program (`cleaner/phix.py`).
6. `bowtie2-build-s --threads N --seed 0`. The host index lives in Linux: `<runtime>/hosts/<id>/`; `host.json`
   holds the SHA-256 of every index file and of the FASTA, what was kept, the Bowtie2 version and the settings.
   Every cleaning checks the index by SHA-256 (as MetaPool databases).
7. The update (`--update`) and the portable disk carry `hosts/` together with `databases/`.

Memory: building needs about 4 bytes per letter + 256 MiB; bee — index ~0.3 GB, cleaning ~0.3 GB; salmon (2.8
Gbp) — building ~11 GB, index ~3.6 GB, cleaning ~3–4 GB. Before building and cleaning MetaCleaner computes the
memory it needs and **refuses** if it is not there: with 7 GB of WSL memory a salmon index has to be built on
a larger PC.

### The record `cleaning.json` (and lines in MetaPool's run log)

- Input: files, SHA-256, reads or pairs.
- Counts: input → removed as host → kept; pairs and singles separately; the check «input = kept + removed»; reads
  too short to judge.
- The pair rule; the host database (organism, accession.version, what was kept, SHA-256 of the FASTA and the
  index); Bowtie2: version, SHA-256 of the program, the full command line, threads.
- Output: files with their SHA-256 and sizes.

When MetaPool gets cleaned files with `cleaning.json` beside them (checked by name, size and SHA-256), it writes
it into the run log and shows shares by **three denominators**: all input reads, after cleaning, classified
[12, 66]. Without `cleaning.json` MetaPool works as before.

## The program

- **Start:** `MetaCleaner.exe` beside `MetaPool.exe` in the same folder, or MetaCleaner in the menu of MetaPool's window; its
  own icon (drawn in code: MetaPool's rings with a broom); its own window, in the frame that MetaPool, MetaCleaner and MetaGenus
  share ([gui.md](gui.md), «Layout»).
- **Language:** MetaPool's — the one MetaPool's window shows when it opens MetaCleaner; MetaCleaner has its own
  language box, saved for all three programs (`work/gui-settings.json`) and applied at once. The same 10 languages
  (`gui/locales`).
- **The window (three sections):**
  1. **New cleaning.** *Host*: the host database. *Samples*: as in MetaPool — a file, an R1/R2 pair, «From folder…».
     *Settings*: threads; «also save the host reads». *Save results to*: always the same folder,
     `<MetaPool folder>/MetaCleaner-results`, each sample in its own folder `<label>_<date-time>` with its own
     `cleaning.json`, published as soon as that sample is done. «Start cleaning» and the progress by sample are in the bar
     at the bottom.
  2. **Host databases**: those that are prepared; «Prepare host database…» (FASTA, organism, accession, unplaced contigs, PhiX,
     the summary by headers, the MT warning).
  3. **Results**: the cleaned samples: reads or pairs, removed as host, kept.
- **In MetaPool:** «From MetaCleaner…» beside «Samples» lists the per-sample folders with tick boxes and adds the
  cleaned files; Krona of a cleaned sample shows a box with the removed reads.
- **Command line:** `tools\MetaCleaner-cli.cmd hosts | summarize | host-build | clean`; inside Linux — `metacleaner`
  (`clean --per-sample` is what the window runs). Exit codes: `0` done, `1` an error, `2` refused, or stopped
  by the window, `130` stopped by Ctrl+C, `kill` or a closed terminal; Bowtie2 ends with it, and nothing unfinished is
  published.
- **Code:** `src/metapool/cleaner/` — window, command line, cleaning; shared with MetaPool — the Linux connection
  (the WSL runtime), languages, theme, file checks. The window runs the runtime's own MetaCleaner only when it is
  the same as this folder's (a release and the runtime it installed), else this folder's code.
- **Linux package:** Bowtie2 2.5.5 built in WSL from its pinned GitHub source, like Kaiju and mpmem
  (`tools/bowtie2/bowtie2-2.5.5-linux-ubuntu24-v1`: programs, the glibc loader, the source archive, SHA-256 of
  every file; `scripts/build_bowtie2.py`). The GPL-3.0 text and the source travel with it [73].

## Checks

| Where | What | Passed when |
|---|---|---|
| Unit tests | classifying headers (chromosome / MT / unplaced); checking SAM against the input (singles, pairs, a name mismatch stops); the pair rule; `.gz`, FASTA, empty lines; refusal by memory | all pass |
| Laptop WSL, synthetic (`tests/runtime/check_metacleaner.py`) | a small «host» + microbial reads with known labels | exactly the intended reads removed; the output a subsequence of the input byte for byte; the same SHA-256 at 1 and 4 threads and on repeat; `--per-sample` folders found by MetaPool |
| Laptop WSL, the contract (`check_metacleaner_contract.py`) | cleaned files → MetaPool MEM and Greedy against plain Kaiju | 0 differences |
| Windows → WSL, the window's way (`tests/packaging/check_metacleaner_window.py`) | the window's own `wsl.exe` command with the configured runtime and a fake older one: a host build, `clean --per-sample`, «Stop» | this folder's code runs with an older MetaCleaner; exactly the host reads removed; every job exits 0; «Stop» publishes nothing |
| The bee (`check_metacleaner_bee.py`, Amel_HAv3.1) | real bee assembly, reads cut from it and reads that are not bee | the share of host found and of other reads kept, recorded |
| Later, on nr_euk | host leakage into nr_euk without cleaning | a number the literature does not have |

Nothing unrun is called passed.

## Later (not in the program yet)

- Deacon as a fast first pass for samples with > 90 % host
  — only after measurements on mixtures [15, 16].
- Masking reference regions similar to expected microbes [14, 35].
- Long reads (Nanopore): minimap2 instead of Bowtie2.
