# Kaiju 1.10.3: how the code is built

A map of the Kaiju sources MetaPool is built around: `vendor/kaiju-1.10.3` (tag `v1.10.3`, commit
`a36cd21d1c04d17a4f7e3744c17e8e8508e69e3b`; authors Peter Menzel and Anders Krogh; GPLv3). It describes structure:
what each part does and how the parts talk. The details of the search itself, with line references, are in
[kaiju_source_audit.md](kaiju_source_audit.md); MetaPool's side is [code_structure_metapool.md](code_structure_metapool.md);
the two side by side: [kaiju_and_metapool.md](kaiju_and_metapool.md). Line counts are of the files as they are.

## At a glance

| | |
|---|---|
| Language | C++11 (classifier and helper programs), C (index library `src/bwt/`), Bash and Perl (`util/`) |
| Own code | ~5,500 lines of C++ in `src/`, ~4,000 lines of C in `src/bwt/`, ~500 lines of scripts in `util/` |
| Bundled third-party code | a subset of the NCBI BLAST+ C toolkit (~36,000 lines: SEG, scoring matrices, statistics), `zstr` (gzip streams, ~600 lines), a producer–consumer queue (66 lines) |
| Dependencies | a C/C++ compiler, GNU make, zlib, pthreads; `kaiju-makedb` also needs `curl`, `wget`, Perl |
| Build | `cd src && make` → `bin/` (12 programs, 2 scripts, 2 data files) |
| Tests | GitHub Actions `ci.yaml`: build, make the viruses database, classify two SARS-CoV-2 samples, compare `kaiju` with `kaiju-multi` and the summed tables (`test/viruses/`) |
| Configuration | command-line options only; no configuration file, no state between runs |

## Directory layout

| Path | Lines | What it is |
|---|---:|---|
| `src/kaiju.cpp` | 452 | `main` of the classifier: options, loading the taxonomy and the index, reading the input, threads |
| `src/Config.{hpp,cpp}` | 99 | all run parameters and pointers to the loaded index and taxonomy (`Mode {MEM, GREEDY}`, limits of 20, SEG parameters, `db_length`) |
| `src/ConsumerThread.{hpp,cpp}` | 1,000 | one worker thread: translation, fragments, SEG, MEM and Greedy search, scoring, E-value, taxids, LCA, output |
| `src/ConsumerThreadx.*`, `ConsumerThreadp.*` | 468 | variants of the worker for `kaijux` / `kaijup` (best database sequence instead of a taxon) |
| `src/ReadItem.{hpp,cpp}` | 28 | one input object: name, sequence 1, optional sequence 2 |
| `src/util.{hpp,cpp}` | 324 | `nodes.dmp`/`names.dmp` parsing, LCA, string helpers, `readFMI` |
| `src/kaiju-multi.cpp` | 534 | several samples on one index in one process |
| `src/kaijux.cpp`, `src/kaijup.cpp` | 716 | best-matching database sequence, DNA or protein input |
| `src/kaiju2table.cpp`, `kaiju2krona.cpp`, `kaiju-addTaxonNames.cpp` | 866 | post-processing of `kaiju.out`: summary tables per rank, Krona input, names and lineages |
| `src/kaiju-mergeOutputs.cpp` | 401 | merging two outputs of the same reads (e.g. two databases) |
| `src/kaiju-convertNR.cpp`, `kaiju-convertRefSeq.cpp` | 615 | building the protein FASTA of a database: accession → taxid, taxon filters, excluded accessions |
| `src/bwt/` | 3,952 | the index library: `mkbwt` (suffix array and BWT), `mkfmi` (compact FM-index), `bwt.c` (backward search, `greedyExact`, `maxMatches`), `compactfmi.c`, `suffixArray.c`, `readFasta.c`, `sequence.c` (alphabets), `multikeyqsort.c` |
| `src/include/ncbi-blast+/` | ~36,000 | NCBI code: SEG low-complexity filter, BLOSUM/PAM matrices, Karlin–Altschul statistics |
| `src/include/zstr/`, `ProducerConsumerQueue/` | 680 | gzip input streams; the bounded work queue |
| `util/kaiju-makedb` | 439 | download and build of the ready databases (`-s refseq`, `nr_euk`, `viruses`, `fungi`, `progenomes`, `rvdb`, …) |
| `util/kaiju-gbk2faa.pl` | 67 | GenBank flat files → protein FASTA with taxids |
| `util/kaiju-taxonlistEuk.tsv`, `kaiju-excluded-accessions.txt` | — | the eukaryote taxa kept in `nr_euk`; accessions left out |

## The programs

| Program | Input → output |
|---|---|
| `kaiju` | `nodes.dmp`, one `.fmi`, reads (FASTA/FASTQ, gzip, single or paired; `-p` protein) → `kaiju.out` (`C/U`, name, taxid; with `-v` score or length, matched taxids and accessions, fragments) |
| `kaiju-multi` | the same for a list of samples, one index load |
| `kaijux`, `kaijup` | `.fmi`, DNA or protein queries → the best database sequence name (no taxonomy); pair mates searched independently |
| `kaiju2table` | `kaiju.out` files, `nodes.dmp`, `names.dmp` → reads per taxon at a rank (`-r`), with `-e` viruses kept as their own taxa, `-c`/`-m` cut-offs |
| `kaiju2krona` | `kaiju.out` → Krona text input |
| `kaiju-addTaxonNames` | `kaiju.out` → `kaiju.out` with names or full lineages |
| `kaiju-mergeOutputs` | two sorted outputs of the same reads → one, by score (`-s`) and LCA/lowest rule (`-c`) |
| `kaiju-mkbwt`, `kaiju-mkfmi` | protein FASTA → `.bwt` + `.sa` → `.fmi` (the only file `kaiju` needs) |
| `kaiju-convertNR`, `kaiju-convertRefSeq`, `kaiju-gbk2faa.pl` | NCBI sources → the prepared protein FASTA (`>accession_taxid`) |
| `kaiju-makedb` | a database name → downloads, conversion, `mkbwt -a ACDEFGHIKLMNPQRSTVWY`, `mkfmi` |

## How `kaiju` runs

```text
main (kaiju.cpp)
 ├─ parse options into Config            (-a mode, -m, -s, -e, -E, -x/-X, -z, -v, -p)
 ├─ parseNodesDmp → unordered_map taxid→parent   (2 million buckets reserved)
 ├─ readFMI → BWT + suffix array + FMI in memory (malloc + fread of the whole file)
 ├─ Config::init → db_length = BWT length − number of records; SEG parameters
 ├─ start z × ConsumerThread::doWork   ← ProducerConsumerQueue<ReadItem*> (capacity 500)
 ├─ read R1 (and R2 in step) with zstr; normalise names; push ReadItem
 └─ close the queue, join the threads

ConsumerThread::doWork (one per thread)
 ├─ take ReadItem; DNA: six-frame translation, split at stops → fragment queue
 │    (protein input: split at non-standard letters)
 ├─ getNextFragment: SEG on demand, re-queue unmasked pieces
 ├─ MEM:    classify_length → greedyExact (longest exact matches)
 │  Greedy: classify_greedyblosum → maxMatches seeds, substitution variants,
 │          BLOSUM62 score, eval_match_scores (≤ 20 equal SIs)
 ├─ Greedy only: E-value from best score, query length and db_length
 ├─ ids_from_SI: taxids from the suffix array (≤ 21), lca_from_ids
 └─ append the line to a buffer; flush under a mutex every 20,000 objects
```

Parallelism is per read: every thread searches the same in-memory index; the output order is not the input order.
There are no checkpoints: a stopped run is started again from the beginning.

## The index

- `mkbwt` builds the suffix array and the BWT of all records concatenated (each record ends with a terminator), in
  `-n` threads, with a sampled suffix array (`-e` exponent). `mkfmi` turns them into the compact FM-index `.fmi`
  (BWT header, suffix array, FMI); the `.bwt`/`.sa` files are then no longer needed.
- The alphabet is the 20 amino acids plus the wildcard and the terminator. Record names keep the
  `accession_taxid` form; the taxid is read after the last `_` at search time.
- The whole `.fmi` is read into RAM; its size (and the taxonomy) sets the memory a run needs. The format stores no
  version or checksum, and integers are native `long` written with `fwrite`.
- The FMI decoder tables are static in `compactfmi.c`, so one process holds one index safely.

## Building a database (`kaiju-makedb`)

1. Download the sources with `wget`/`curl` (RefSeq genomes, NCBI nr and `prot.accession2taxid`, proGenomes, RVDB),
   plus `taxdump` (`nodes.dmp`, `names.dmp`, `merged.dmp`).
2. Convert to one protein FASTA: `kaiju-convertNR` (nr: accession → taxid, taxa filter, `nr_euk` keeps the eukaryote
   list), `kaiju-gbk2faa.pl` (GenBank files), `kaiju-convertRefSeq`.
3. `kaiju-mkbwt` and `kaiju-mkfmi` over the whole FASTA. The README advises
   ≥ 500 GB of free disk, and its table (late 2024) gives the RAM to search and to build: nr_euk 250 GB (432 GB to
   build), nr 219 (491), refseq 111 (144), viruses 0.5 (0.6).

## Design traits that matter downstream

- **One index per process, held whole in RAM.** The search is made for one index; `kaiju-mergeOutputs` joins the final
  answers of two runs.
- **Search decisions depend on the whole index**: the MEM early stop at position 1, the longest-seed-per-end rule of
  Greedy, the caps of 20 SIs / 21 taxids applied before the LCA, and E-value from the whole index length. This is
  why final answers of index parts cannot be merged into the monolith's answer (proof by counterexamples in
  [equivalence_report.md](equivalence_report.md)).
- **A run is one command**: options in, output out.
- **Small, flat code**: a handful of classes, no plug-in layers; options are parsed by hand with `getopt`; errors go to
  `stderr` with an exit code.
- **Output as the interface**: the helper programs read `kaiju.out` and the NCBI dumps; nothing else ties them
  together.
- **Testing**: an end-to-end CI scenario on the viruses database.
