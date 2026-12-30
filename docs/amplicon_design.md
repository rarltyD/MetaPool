# MetaGenus — design

**MetaGenus** analyses **amplicon (metabarcoding)** data: today 16S, for bacteria and archaea; ITS for
fungi and 18S for eukaryotes in general are in this design for later. It is a third program beside
MetaPool and MetaCleaner — its own icon, window and command line, in the same folder, in the same Linux
system (WSL, or the computer's own Linux). The name, like «MetaPool» and «MetaCleaner», is
**never translated**.

How to use the program is in [metagenus.md](metagenus.md). The field review this design rests on is
[amplicon_review.md](amplicon_review.md): «review §4.1» points there, a plain «§4» to a section of this document.

**What is built: the program for 16S** — both engine packages, the reference, the route, the tables, the
report, the command line, the window, its place in the release folders. The route was checked before there was a program: from
the merging on, on invented communities (§3.2), and whole, on published reads, mock communities of
known composition and guts of honey bees (§3.3). The program is checked against that and against the same commands by hand
(§9). **Not done: reads of a study of our own, the same reads through another route of the field, a review by somebody who did not
write it.** A number marked *(estimate)* was not measured.

**MetaGenus does bacteria and archaea (16S) only.** Fungi (ITS) and eukaryotes (18S)
stay in this design — §2 keeps all three, so the shape of the program does not have to change when they are added; §7 says
what that saves and what it costs.

## Why a third program and not a mode of MetaPool

MetaPool answers one question: *what does plain Kaiju say about every read of a shotgun library,
against a protein database too large for memory?* Amplicon data share almost nothing with that:

- no protein search, no Kaiju, no database parts — the whole reference is tens to a few hundred MB
  (review §4.1), and only naming the ASVs needs much memory (§7);
- the unit of the answer is not a read but an **ASV** — a sequence shared across samples and studies
  (review §2.1);
- the heavy work is **not** the search. It is primer handling, denoising and the bookkeeping that makes
  the result publishable (review §5).

Putting that in MetaPool would mean a second contract, a second results format and a second meaning for
every control in the window. MetaCleaner already set the precedent for a separate program in the same
style and the same ZIP ([metacleaner_design.md](metacleaner_design.md)), and that is the shape to copy.

## The contract

MetaPool's contract is «every read gets the answer of plain Kaiju». An amplicon tool has no monolith to
equal, so the honest analogue is:

- **Every analysis equals the same pinned engines run by hand, command for command, byte for byte.**
  The window types no commands the user cannot see; the record holds every command line in full, and a
  check re-runs them by hand and compares the files.
- **Nothing is computed twice in two places.** Diversity numbers, filters and tables are computed once,
  from the published ASV table, by code that is tested on its own.
- **Limits refuse a job; they never drop reads silently.** Every read that leaves the analysis leaves
  it at a named step, counted in `reads.tsv` (§5).
- **Nothing unfinished is published.** A stop, a refusal or a closed window leaves no partial results
  folder, as in MetaPool and MetaCleaner.
- **Every input file is pinned by SHA-256** — reads, reference package, engine binaries — and checked
  before every run.

---

## 1 · Which engine does the work

This is the one decision that shapes everything else. Three routes were considered.

| | **A · VSEARCH** | **B · DADA2 in R** | **C · QIIME 2** |
|---|---|---|---|
| What it is | One C++ program that merges pairs, filters, dereplicates, denoises (UNOISE3), removes chimeras, classifies (SINTAX) and writes the table | The denoiser most papers cite; an R/Bioconductor package with compiled C++ | The field's framework: ~30 plugins, including q2-dada2, q2-deblur, q2-vsearch, q2-cutadapt, q2-feature-classifier, q2-diversity |
| Current version | 2.33.0, 16.12.2026 | tracks Bioconductor | 2026.10 (now branded «rachis») |
| Licence | **Dual GPL-3 or BSD-2-clause** | LGPL-3 (R itself GPL-2/3) | BSD-3-Clause |
| How it is built | **Plain Makefiles, no `configure`. Needs g++, GNU make and zlib's header — without the header the build silently has no `.gz`** | R + gfortran + BLAS + ~25 Bioconductor packages | **conda or Docker only.** No pip, no source build |
| Fits this project's packaging | **Yes — done: `scripts/build_vsearch.py`**, on the model of `build_bowtie2.py`; the same program from two builds | Possible, but a large build of its own | **No.** conda resolves at install time; there is no SHA-256 pinning of every file and no source archive |
| Size | **8.9 MB** the package: the program 1.3, its own libraries 6.2, its source 1.2 | hundreds of MB *(estimate)* | several GB in the Linux system *(estimate)* |
| Memory | 64-bit, SIMD + threads; "designed for rather short sequences" (slow above ~5,000 bp — irrelevant here) | "a HiSeq lane can be processed on 8 GB" | as its parts |
| Windows | via WSL, like everything here | via WSL | WSL only — "On Windows, set up WSL first" |

Sources: [vsearch](https://github.com/torognes/vsearch),
[vsearch manual](https://manpages.debian.org/testing/vsearch/vsearch.1.en.html),
[DADA2 big data](https://benjjneb.github.io/dada2/bigdata.html),
[QIIME 2 install](https://library.qiime2.org/quickstart/amplicon),
[QIIME 2 distributions](https://github.com/qiime2/distributions).

**Built: route A. Route B stays possible as a second engine later.**

Why:

1. **It is the only one that fits the contract.** A program built from a pinned source archive by
   `make`, with the SHA-256 of every produced file, is exactly what this project already does for Kaiju,
   mpmem, mpgreedy and Bowtie2. A conda environment cannot be pinned that way.
2. **It fits a laptop**, with the reference cut to the amplified region (§3.1, §7). One process, no R session,
   no Java.
3. **One tool covers the whole route.** Merging, filtering, dereplication, UNOISE3 denoising,
   `--uchime3_denovo` chimera removal, SINTAX classification and the OTU/ASV table are all `vsearch`
   subcommands — so the pipeline is one chain of one program, which is far easier to pin, to record and
   to check by hand than a chain of five.
4. **It suits several sequencing runs.** DADA2 learns an error model and the model must be learned *per
   run*; UNOISE3 learns none, so runs can be pooled with one fewer thing to get wrong (review §2.1 — ASVs are
   comparable across runs by construction).

What it costs, stated plainly:

- **UNOISE3 + SINTAX is a less common citation than DADA2 + naive Bayes.** Both methods are published, and
  *USEARCH's* UNOISE3 was one of only two pipelines with perfect specificity in a mock-community benchmark
  (review §2.1). VSEARCH's own implementation was not in it; on invented communities and on a real mock community it left
  exactly what the method's rule says (§3.2, §3.3). That is defensible in a paper. But if a reviewer asks «why not DADA2», the answer
  will be about packaging, not biology. That is an honest answer, and whoever uses the program should know it
  before choosing.
- **No pre-trained classifiers.** QIIME 2 ships ready-made SILVA and UNITE classifiers; here the
  reference is converted by MetaGenus itself (§4).
- **No phylogenetic tree**, so no UniFrac and no Faith's PD in version 1 (§7).
- **2.33.0 was a week old when it was pinned, and it has a fault**: merging on 5 threads or more now and then loses
  pairs or joins the wrong mates, with exit code 0 ([vsearch_merge_fault.md](vsearch_merge_fault.md)). On one thread
  it does not happen, and one thread per sample costs nothing here (§3.2). It is a warning about new releases:
  every step that runs on several threads is checked against one thread before a VSEARCH is pinned.

Primer removal is the one step VSEARCH does not do. **cutadapt** (MIT, Python ≥3.9,
[PyPI](https://pypi.org/project/cutadapt/)) is the tool the whole field uses for it, including the
DADA2 ITS tutorial and nf-core/ampliseq (review §2 and §3). It runs on the Python the runtime has already: its authors' six
wheels, unpacked into a package with the SHA-256 of every file (`scripts/build_cutadapt.py`, §7). Writing
our own primer trimmer was considered and rejected: the read-through case (review §3) is subtle, cutadapt is
the tested implementation, and the contract gains nothing from a home-made one.

---

## 2 · The three modes

The marker decides the recipe, not a parameter (review §3). **Version 1 is the first column only**, so its window asks for no
mode; the other two are here so that adding them later changes no structure.

| | **Bacteria and archaea (16S)** — version 1 | **Fungi (ITS)** — later | **Eukaryotes (18S)** — later |
|---|---|---|---|
| Primer pairs offered | six, below, and *primers of your own* | ITS1F/ITS2 (ITS1), gITS7/ITS4 and ITS3/ITS4 (ITS2), ITS1F/ITS4 (full), *custom* | TAReuk454FWD1/TAReukREV3 (V4), 1391F/EukBr (V9), *custom* |
| Truncate reads to a fixed length | offered, off by default | **refused** — would delete real variants (review §3) | offered for V9, off by default |
| Length window for the merged read | from the pair, below | by region, wide (ITS1 ~100–500, ITS2 ~100–500) | from the pair |
| Reference | SILVA / GTDB / Greengenes2 — the user's file | UNITE — the user's file | PR2 — the user's file |
| Removed after classification, by default | chloroplast and mitochondrial ASVs (review §6.3), and anything not Bacteria/Archaea | anything not Fungi | **nothing by default**; the host (Apidae 18S) is offered as a tick box with a warning |
| Warning shown | «plant organellar DNA from pollen can be most of a bee library» | «merging long ITS discards the long fungi; consider R1 only» | «the host is a eukaryote and may dominate» |

The pairs of version 1 (`genus/primers.py`; the letters and where they come from: review §1.1). The lengths are the window for a
merged read, chosen from what SILVA 144 has between the same primers:

| Pair | Region | Letters between the primers |
|---|---|---|
| 341F/805R | V3–V4 | 350–480 |
| 515F/806R, today's and that of 2011 | V4 | 200–300 |
| 27F/338R | V1–V2 | 230–400 |
| 515F/926R | V4–V5 | 320–430 |
| 799F/1193R | V5–V7 | 330–440 |

**Primers of your own** need both sequences and the shortest and the longest length between them; a reference is cut for them as for
the known ones. They keep the program from being a fixed list, but only for a gene that behaves like 16S: a nearly fixed length,
pairs that overlap. A marker of varying length such as ITS needs the handling of review §3, which is not there. No other gene
than 16S was tried.

### 2.1 · Several sequencing runs in one analysis

A study is often sequenced in several runs. MetaGenus treats the **run** as a property of a
sample, shown in the list and written into the tables and the record, because batch effects between runs are a real
confounder a reviewer will ask about. When every group was sequenced in runs of its own, a difference between the groups cannot
be told from one between the runs, and the program says so before it begins. ASVs are identical sequences, so the tables merge
without re-clustering — this is the single largest practical advantage of ASVs here (review §2.1).

---

## 3 · The route, step by step

What MetaGenus runs (`genus/route.py`), with the usual settings. Every value is a visible setting (§6), except the single
thread of step 2, the 0.97 of step 8 and the highest quality taken, 60; every command line goes into `run.json` and
`commands.sh`.

```
per sample, several samples at once:
  1  cutadapt  -a "^FWD...RC_REV"  -A "^REV...RC_FWD"  --discard-untrimmed
               -e 0.1  -O 3  --minimum-length 50  --pair-filter=any  [--revcomp]
               --json s1.cutadapt.json  -o s1.1.fq  -p s1.2.fq  R1 R2
  2  vsearch --fastq_mergepairs s1.1.fq --reverse s1.2.fq --threads 1
               --fastq_minovlen 10 --fastq_maxdiffs 10 --fastq_allowmergestagger
               --fastq_minmergelen L1 --fastq_maxmergelen L2 --fastq_qmax 60
               --relabel r --relabel_keep --sample s1  --fastqout s1.merged.fq
  3  vsearch --fastq_filter s1.merged.fq --fastq_maxee 1.0 --fastq_maxns 0
               --fasta_width 0 --fastaout s1.filtered.fa
  4  vsearch --derep_fulllength s1.filtered.fa --sizeout --fasta_width 0 --output s1.unique.fa

over all samples together (samples.fa: the unique.fa of every sample, one after another):
  5  vsearch --derep_fulllength samples.fa --sizein --sizeout --fasta_width 0 --output unique.fa
  6  vsearch --cluster_unoise unique.fa --minsize 8 --unoise_alpha 2.0
               --sizein --sizeout --fasta_width 0 --relabel ASV --centroids denoised.fa
  7  vsearch --uchime3_denovo denoised.fa --abskew 16.0 --sizein --sizeout --fasta_width 0
               --nonchimeras asv.fa --chimeras chimeras.fa
  8  vsearch --usearch_global samples.fa --db <asv.fa and chimeras.fa together> --id 0.97
               --sizein --otutabout table.tsv          (then the rows of the chimeras are left out)
  9  vsearch --sintax asv.fa --db <the reference cut to the primers> --sintax_cutoff 0.8
               --sintax_random --randseed 1 --tabbedout names.tsv       (then its lines are sorted)
```

A sample of one file, whose reads hold both primers (merged by whoever made them), has step 1 with one linked adapter, no step
2, and the length window in step 3.

Notes that matter (the «traps» were met while the route and the program were checked):

- **Trap: merging runs on one thread** (step 2), several samples at once. On 5 threads or more, 3 for `.gz`, VSEARCH
  2.33.0 now and then loses pairs or joins the wrong mates and ends with exit code 0
  ([vsearch_merge_fault.md](vsearch_merge_fault.md)). The number is not a setting.
- **Trap: the names of the samples** (step 2). VSEARCH finds a read's sample in its name, and cuts names at the first
  space. Illumina's names have one, so `--sample` alone, or `--relabel <sample>.` with a sample called `bee-1`, put every
  sample into **one column, without a word**. So the reads are renamed (`--relabel r`), the samples are `s1`, `s2`… inside
  the route, whatever the user calls them (a space or a `;` in a name merges samples the same way), and the published
  table gets the user's names back.
- **Trap: reads of chimeras** (step 8). A chimera's reads resemble one of its parents. Counted against the ASVs alone, up to
  12 % of them went to an ASV, and one count of an ASV in a sample came out 12 % too high. So the reads are counted
  against the ASVs and the chimeras together, and the rows of the chimeras are left out and reported.
- **Trap: files out of step.** VSEARCH joins the reads by their place in the files and does not compare their names: with R2
  moved by one record 1,539 of 15,684 pairs were still merged, without a word about it. cutadapt does compare them, every pair of
  a sample, and stops at the first that differs; the program then refuses in words. It mends nothing.
- **Trap: qualities of sequencers before 2011** (Phred+64). VSEARCH reads them 31 too high without a word, and every read
  passes the filter. No sequencer gives more than 60, so `--fastq_qmax 60` refuses them. Up to there it changes no byte.
- **The order of the samples is part of the input** (steps 5–8). Sequences with equal counts stand in the order in which they came,
  so the same samples in another order do not give the same bytes: ASVs may be numbered otherwise. The order of the user's table
  is kept and recorded.
- **Reads in both directions.** Some libraries have the reverse primer first in a part of the pairs. With the setting for it,
  cutadapt's `--revcomp` tries a pair as it is and with its reads exchanged (a single read also turned round) and takes the
  better one. Without it such reads are left out, and the program says so before it begins, or does not begin when they are the
  most. (Two runs of cutadapt, the second on what the first left, would count the pairs that are too short twice.)
- **Both primers of a read are cut as one «linked adapter»** (step 1, the form of
  [cutadapt's own recipe](https://cutadapt.readthedocs.io/en/stable/recipes.html)). The first must be there,
  the second is cut when the read reaches it. Two adapters
  (`-g ^FWD -a RC_REV`) would be wrong: cutadapt takes **one** adapter off a read unless told otherwise. On real V4 reads
  that form leaves a primer in most of them, and nothing warns: as many pairs are kept, but 3.7 % of all are right
  letter for letter instead of 72.6 %, and not one of nine true sequences is found (§3.3).
- **Pairs whose reads run past each other are merged too** (`--fastq_allowmergestagger`, step 2). A V4 fragment, 253 letters,
  is shorter than a read of 300, so each read runs into the other primer. At the poor end of a read cutadapt often does not
  recognise it, the read stays longer than the fragment, and `--fastq_mergepairs` refuses the pair unless told otherwise. On
  real V4 libraries 66.6 % of the pairs were kept without this, 87.2 % with it (§3.3). Merging cuts the overhang off; no
  primer was left on any merged read.
- **One analysis holds samples of one kind and one pair of primers** (steps 5–7). UNOISE3 judges a sequence by the counts of
  the whole analysis. A rarer gene copy of *E. coli* has 1/6 of the reads of the common one, and in its own mock community it is
  found. Denoised together with another mock that has the common copy too, it was 1/18, and was taken for an error (§3.3). So
  a mock community sequenced as a control is also denoised by itself.
- **Defaults taken from the tools, not invented.** `--fastq_minovlen` 10, `--fastq_maxdiffs` 10, `--minsize` 8, `--unoise_alpha`
  2.0 and `--abskew` 16.0 are VSEARCH's own; cutadapt `-e 0.1` and `-O 3` are nf-core/ampliseq's (review §2). `--fastq_maxee` 1.0,
  `--id` 0.97 and `--sintax_cutoff` 0.8 have no default in VSEARCH and are the usual values. The settings of steps 1–3, 6 and 7
  were changed one at a time on real reads, and none was better on balance. Looser
  merging or filtering, or trimming poor ends first, keeps up to 6 % more of the pairs and finds the same true sequences;
  5 differences instead of 10 cost the bees 16 % of the pairs.
- **`--minsize 8`** is the setting most likely to need changing: a real sequence with fewer than 8 reads in all
  samples together is not called. The window shows what it left out. At 4 the mocks got 3 and 9 false sequences instead of
  0 and 2, and the bees 800 ASVs instead of 390.
- **What UNOISE3 cannot tell apart**, by its rule and in every run of §3.2 and §3.3: a variant one letter away from a
  sequence that is 8 or more times as frequent, or two letters away from one 32 or more times as frequent — and a variant that
  differs **only by missing or added letters, however frequent it is**. Its reads are counted with its neighbour.
- **What UCHIME3 leaves in**: a chimera with more than 1/16 of the reads of either parent.
- **Step 8 maps reads back to ASVs at 97 %**, which is how VSEARCH builds the table. This is *not* OTU
  clustering — the ASVs are already called; it is read assignment. Worth saying in the report, because
  it looks like 97 % clustering at a glance. Each different sequence of a sample is searched once and counts for all its
  reads: the same table as searching every read, for about a quarter of the work.
- **SINTAX draws at random** (step 9): without a seed two runs differ, so the seed is fixed and recorded. Its lines come in
  another order on several threads and are sorted. It prints two digits of a name's support and compares the whole of it, so a
  printed 0.80 can lie below 0.8: the names that count are the ones SINTAX itself accepted (the last column of `names.tsv`).
- **Every read is counted at the step where it leaves**, and the numbers must add up: those of the files are those without
  primers, too short, not merged, poor, near nothing, chimeras, taken out by a filter, and kept. When they do not, nothing is
  published.
- **Not in version 1, kept here for later:** ITS changes steps 2 and 3 — a wide
  `--fastq_minmergelen`/`--fastq_maxmergelen` window instead of a narrow one, no truncation at all, and
  a «R1 only» variant that skips step 2 entirely and filters R1 directly (review §3). Step 1 stays as it is.
- **Chloroplast and mitochondria** are removed after step 9 by their names in the reference (§4.1), counted, and reported
  (review §6.3).

### 3.1 · Cutting the reference to the amplicon

A standard extra step: trim the reference database to the region the primers amplify, with the same primer sequences.
A package holds the whole genes and a cut for each region asked for (§4); more cuts can be made later. Measured on SILVA 144:

| Reference | Sequences | SINTAX's memory | Names of the ASVs of §3.3, by reads |
|---|---|---|---|
| whole genes, eukaryotes too | 905,628 | **4.8 GB** (3.2 GB without the 247,096 eukaryotes) | — |
| cut to V3–V4 | 626,180 | **1.0 GB** | the same genus as from the whole one, or none from both: 99.0 % (a mock), 98.0 % (bees) |
| cut to V4 | 628,239 | **690 MB** | the same: 100 % (a mock) |

Where they differ, one of the two gives a genus and the other none, nearly always the cut one; **they never gave different
genera.** So the cut one is as good and takes a quarter of the memory or less, and the whole one needs a laptop with nothing
large beside it. It is used when there is no cut for the primers, and the window and the report say so.

An entry that does not hold both primers is lost: 5 % of the bacteria and archaea for V3–V4 and for V4, but **more than half for
V1–V2**, most likely because 27F lies at the very beginning of the gene, which many entries do not reach. For bacteria absent
from the reference the cut one was worse on the invented communities: a wrong genus in 4 of 16 against 2 (§3.2).

**Trap: cutadapt takes the first place where a primer fits, not the best one.** Bacteria differ from a primer in a letter or two, so it
is looked for with up to 20 % of errors; but with that alone the primers of V3–V4 were found too early in 32,116 of the 488,825
sequences that have both letter for letter. Those were lost or cut in the wrong place, and 70 of 6,004 named groups lost all
their sequences. So a cut is three searches in one command, without errors, with 10 % and with 20 %, and the best place of all is
taken: all 488,825 are cut exactly, and those of the four other regions too.

### 3.2 · What was run on 23.12.2026

`tests/runtime/check_vsearch_route.py` makes a community, sequences it, runs steps 2–9 and compares the result with what was
put in. The primers are cut by their length instead of cutadapt. Six samples of 33 species, 11 strains (one or two letters
changed, or one to three missing or added), 15 PCR chimeras, 1 % of reads that are no 16S; pairs of 2×300 over V3–V4, with MiSeq-like
qualities. **Seven communities, 622,058 pairs, 587,040 reads after the filter; all seven checks passed in each.**

| Question | Answer |
|---|---|
| Are the right sequences found? | **287 of 287, none missing, none extra** — exactly what the published rules of UNOISE3 and UCHIME3 leave |
| Does every read have an account? | Yes: input = kept + removed at every step |
| Do the counts hold? | 99.97–99.99 % of the reads go to the ASV of their own sequence; the worst count of 50 or more is off by 0.6–2.4 % (against the ASVs alone by up to 12.1 %) |
| Does the quick search miss the nearest ASV? | No: in one community 90,077 of 90,103 reads in their own ASV, the same as with the exhaustive `--search_global` |
| Are small counts to be trusted? | No: in every community 2–5 counts, of up to 9 reads, stand for an ASV the sample does not hold |
| Names, when the reference holds them | genus right 250 of 250, species 219 of 219, the chloroplast named |
| **Names, when it does not** | **species absent, its sister present: the sister's name in 31 of 31**; genus absent: a wrong genus in 2 of 16 (whole reference), 4 of 16 (cut) |
| Do threads change the answer? | Denoising, chimeras, counting, names: 840 runs on 2, 8 and 16 threads, always the answer of one thread. **Merging: yes** |

What this means for the program: **a species is never a name**, whatever its support. Where the database has them, they stand in
one column of `taxonomy.tsv`, with their support and a note; the name of an ASV, the other tables, the page and the chart stop at the genus. An invented genus has two species, which is the worst case, but no reference holds every
bee symbiont. And an ASV with a handful of reads in a sample is not evidence that it is there (§6).

What it does not show — real reads, whose errors are not independent, cutadapt, a real reference — is in §3.3.

### 3.3 · Published reads, 24.12.2026

`tests/runtime/check_real_amplicons.py` runs the whole route, with cutadapt and SILVA 144, on 24 published MiSeq libraries,
1,406,058 pairs. Sixteen are mock communities over V3–V4 and V4
([Abellan-Schneyder et al. 2021, mSphere](https://www.ncbi.nlm.nih.gov/pmc/articles/PMC8544895/)): ZymoBIOMICS, whose maker
publishes the genomes, so that every true sequence is known; ZIEL-I and ZIEL-II, 13 and 19 species known by name. Eight are
guts of honey bees over V3–V4 ([Castillo et al. 2025, Insects](https://www.ncbi.nlm.nih.gov/pmc/articles/PMC11855267/)).

**All nine checks pass. The first run failed three of the eight written by then.** Each time the answer written down
beforehand was wrong, not the route, whose counts have not changed since.

| Question | Answer |
|---|---|
| Are the right sequences found? | ZymoBIOMICS by itself, V3–V4: **11 of 12, none false**. The twelfth, one gene copy of ten in *Bacillus subtilis*, is one UNOISE3's rule does not keep apart. V4: **9 of 9**, and two more: a chimera of 12 reads and 13 reads of a neighbouring sample |
| Are all the species there? | All of ZIEL-I and ZIEL-II, in every replicate and over both regions; 99.9–100 % of the reads are in their ASVs |
| Do the shares hold? | **The route adds next to nothing of its own**: within 0.4 points of the raw reads counted by their letters, without cutadapt and VSEARCH. The reads themselves are off: *Limosilactobacillus fermentum* has 13–16 % of them instead of 18.4 %, and in one library of six 9 %, while *E. coli* has 18.5 % there instead of 10.1 % |
| Names | The right genus for 93 ASVs, no genus for 15, **a wrong one for none**. Without a genus stay *Salmonella*, *Citrobacter*, *Klebsiella*, *Enterobacter* and a rare gene copy of *Staphylococcus aureus* |
| Reads that are not the sample's own | A ZymoBIOMICS sample holds 10 true ASVs over V3–V4 and 9 over V4, and has 13–31 in its column. The others are reads of the neighbouring samples, at most 0.024 % of the sample's reads each, and one chimera, 0.03 % |
| The bees, beside the paper's table (DADA2, SILVA 138) | 390 ASVs, 374 in the paper. The same classes and genera in the same order; the largest gaps are 3.7 points for a class (Bacilli 67.5 and 63.8 %) and 2.4 for a genus (*Bifidobacterium* 7.6 and 10.0 %). The five core genera of review §6.1 are there, and *Frischella*. Chloroplasts 34 reads, mitochondria none |
| Are real bacteria thrown out as chimeras? | No sign of it. 844 chimeras hold 21.6 % of the bees' reads, and 3 of them are known sequences in SILVA; of the 390 ASVs 85 are, with 61 % of the reads |
| Pairs kept | V4 85–90 %; V3–V4 55–73 % in the mocks, 73–77 % in the bees |
| Do threads change the answer? | No: denoising, chimeras, counting and names are the same on one thread |

What this means for the program:

- **An ASV counts as present in a sample from 0.1 % of its reads, and from 10 reads** (§6). In the mocks that left out all
  reads of neighbouring samples and, in ZymoBIOMICS, every false sequence, but no species; the rarest, *Microbacterium
  flavum*, has 0.2–0.3 %. The value was chosen on these very reads, so it is a proposal, not a proof. It is a mark, not a
  filter: the counts stay in the table, because in the bees 6.6 % of the reads are in counts below it, and nobody can say
  which of them are true. The published 0.25 % is another rule and does not remove strays (review §5).
- **The best name below the cutoff is shown with its support.** *Bartonella*, a bacterium of the bee gut, holds 1.0 % of the
  bees' reads and gets 0.65–0.72 of the votes, so at 0.8 it has no genus. Nothing wrong is said, but without the guess
  the report would look as if it were not there.
- **Genera have new names in SILVA 144** (§4.1), and a table from an older paper has to be compared with that in mind.

That check had a reference cut in one search, with the trap of §3.1. What it does not show: the route through the program (§9 does); names of
species; real negative controls; several runs in one analysis; a whole MiSeq run; the same reads through DADA2 or QIIME 2 (§9).

---

## 4 · Reference databases: one mechanism

The user downloads databases themselves (they are large, licensed, and change yearly, review §4.1), so
MetaGenus never downloads and never hard-codes a list. It has **one** mechanism (`genus/reference.py`) — a *reference
package*, made once, a folder in `<runtime>/references`:

```
<id>/reference.json   name, version, source, licence, citation; how the headers were read; the SHA-256 of the input and of every file;
                      per file the sequences, the names per rank, the lengths, the memory SINTAX takes
     whole.fa.gz      every sequence:  >accession;tax=d:Bacteria,p:Bacillota,…;
     V3-V4.fa.gz      the letters between the primers, a file for every region it was cut for
```

Preparing one:

1. The user gives a **FASTA** and, if the format needs it, a **table of names**, and the database's **name, version, source (address or
   DOI) and licence** — all four are required, because SILVA and UNITE both require citation and the licence is not always stated on
   the download page (review §4.1). For SILVA's own file the window fills them in.
2. MetaGenus **recognises the format** from the first 3,000 headers and converts it to one form, SINTAX's. It knows SILVA's own FASTA, of
   release 144 and of those before (§4.1); ranks marked `d__`, `p__`… (GTDB; Greengenes2 and QIIME exports with their table of
   names); and a file in SINTAX's form already. **Every header of the file must keep to the form**, or the file is refused with that header. For
   any other form the user is shown the first header and types what each field is. Only SILVA 144 was tried on its real file; the others
   on invented headers written like theirs.
3. Fillers in the place of a name (`Incertae Sedis`, `uncultured …`, `unknown …`) are left out and noted, and so is the name the depositor gave
   (§4.1). An aligned file, a sequence that is there twice and other letters than those of DNA and RNA are refused.
4. **The package is tried**: 200 of its own sequences are named with it, and their own genus must come back, or none. A conversion that shifts the
   ranks shows here.
5. Every analysis checks the SHA-256 of the file it uses, before and after, and refuses on a mismatch. The reference's name, version, source, licence and
   citation are in the report and in `run.json`.
   **[Licences](amplicon_review.md#41--the-reference-databases): SILVA is CC BY 4.0 (academic and commercial, with attribution).**
   For any other database MetaGenus records what the user declares. It redistributes none of them.

An analysis has one reference: the taxonomies of two are mutually inconsistent (review §4.1).

### 4.1 · SILVA 144 as its file really is

`SILVA_144_SSURef_NR99_tax_silva_trunc.fasta.gz`, 905,628 sequences, was read whole on 24.12.2026. Several things in it
would have gone wrong without a word; `check_metagenus.py` compares every name and every letter of the package with the file:

- **A bacterium's path has eight fields**: domain, *kingdom*, phylum, class, order, family, genus, and the name of the
  organism. The kingdom is new in 144. A converter written for the seven fields of older releases would shift every rank by
  one. So the number of fields is counted, and with another number the file does not pass for SILVA's: the user is asked (§4,
  step 2). Eukaryotes have 2–20 fields, of which only the domain is read.
- **The last field is the depositor's word, not SILVA's.** SILVA curates where a sequence belongs. At least five sequences
  deposited as *Pseudomonas* lie in *Bacillus*, and one deposited as *Bifidobacterium longum* has the letters of *E. coli*. So
  that field is not given to SINTAX as a species.
- **«Incertae Sedis» is a filler, not a name**, and it stands for the genus of 184,982 of the 658,532 bacteria and archaea. It
  is left out. The file has it in two more spellings, `Incertae Sedis?` and `Incertae-Sedis`, and a comparison with the exact words
  lets these through as a genus. The check of §3.3 compares so; none of its ASVs got that name. The program knows all three.
- **`--other` after a name**: «The suffix “--other” was introduced to mark clades that do not encompass the sequence of the
  respective nomenclatural type, but contain sequences that are considered to belong to the taxon»
  ([SILVA's taxonomy page](https://www.arb-silva.de/documentation/silva-taxonomy)). `+` joins two names, and 24 genera lie under
  more than one parent. All are kept as they are, and the report explains `--other` when it shows one.
- **Chloroplasts are an order, mitochondria a family**, both inside Bacteria (27,030 and 17,947 sequences). The filter of §3
  looks for exactly these.
- **The genera are newer than those of most papers**: *Prevotella copri* is a *Segatella*, *Clostridium ramosum* a
  *Thomasclavelia*, *Atopobium parvulum* a *Lancefieldella*; the bees' *Bifidobacterium* is `Bifidobacterium--other`. The report
  names the release beside the names.
- The letters are RNA, U for T, and are converted. Spaces inside a name are safe: SINTAX keeps them (tried).

---

## 5 · What comes out

One folder per analysis, `MetaGenus-results/<name>_<date-time>/`, published only when the analysis is
complete. The tables are in English, for they go into papers and other programs; the report is in the language of the window.

| File | What it is |
|---|---|
| `asv.fasta` | the sequences of the ASVs kept |
| `asv_table.tsv` | reads: ASVs × samples, with the path of names |
| `taxonomy.tsv` | every ASV, those taken out too and why: every rank with its support, the name that counts, the best name below the support (§3.3), its reads, in how many samples it has reads and in how many it counts as present, the database; a species is marked «not confirmed» (§3.2) |
| `taxa/<rank>_reads.tsv`, `…_percent.tsv` | the same by phylum, class, order, family, genus. What has no name at a rank stands under the last name it has |
| **`reads.tsv`** | **per sample: reads → with primers → merged → good → in ASVs → kept**, and how many ASVs. The first table a reviewer reads (review §5) |
| `filters.tsv` | the same reads by the reason why they left: no primers, too short, not merged, poor, too rare to be told from errors, chimeras, chloroplasts, mitochondria, other domains, controls, few reads. The rows add up to the reads of the files |
| `controls.tsv` | with negative controls: every ASV found in them, beside what the samples have of it (review §5) |
| `alpha.tsv` | observed ASVs, Shannon, Simpson, evenness — at one depth for all, and of all reads. **No Chao1 or ACE**: invalid on ASVs (review §2.1) |
| `beta/` | from three samples on: Bray–Curtis and Jaccard distances, the axes of a PCoA, and the PERMANOVA of the groups the user named |
| `rarefaction.tsv` | the curve of every sample: how many ASVs are expected at fewer reads |
| `samples.tsv` | the samples as they were given; the window and the command line read it again |
| `report.html` | one page, no internet needed: the bacteria per sample by rank, where the reads went, diversity, the heatmap and the map of the samples, the controls, the ASVs, how it was done, what to cite, and what such data cannot tell |
| `krona.html` | the bacteria of every sample as a Krona chart (`--no-krona` leaves it out) |
| `run.json` | the record: the settings and which are not usual, every command, version and SHA-256, the reference, the reads after each step, time and memory of each command, the SHA-256 of the results |
| `commands.sh` | the commands of cutadapt and VSEARCH, to be run by hand in an empty folder: they leave files with the SHA-256 of `run.json` |
| `README.txt` | what the files are |

`run.json` is the analogue of `cleaning.json` and `resources.json`; with `commands.sh` it is what makes the analysis
repeatable by hand, which is the contract.

**Does Krona fit amplicon data?** Partly, and it should not lead. Krona draws *one* hierarchy with
counts, which an ASV table is — so it works, and this project already installs Krona
(`scripts/install_krona_tools.py`). But amplicon studies live on
**comparison between samples and groups**, and a sunburst of one sample at a time hides exactly that.
What the field actually prints is a **stacked barplot per sample** at genus or family level, plus a
heatmap and an ordination. So the report has these, and Krona is a file beside it, with one chart for all samples
to choose from, as MetaPool's results have.

---

## 6 · The fine settings

The disputed parameters of review §7 belong on the surface: a library often needs one of them changed. The window follows MetaPool's
pattern: the two that depend on who made the reads in sight, «More settings» for the rest. A changed one says what is usual, the
report lists the changed ones, and the command line has an option for each (`Settings` in `genus/route.py`: one list for the
window, the command line, the help and the record).

| Group | Setting | Usual | Why it is exposed |
|---|---|---|---|
| **Primers** | the pair, or both sequences and the lengths between them | V3–V4 | the one thing only the user knows |
| | the primers were cut off already | off | then they are not looked for; when they are still there, the analysis does not begin |
| | a part of the reads runs the other way | off | §3 |
| | errors allowed in a primer (`-e`) | 0.1 | degenerate primers and old kits need more |
| | letters of the other primer at a read's end that are enough (`-O`) | 3 | reads longer than the fragment: V4 on 2×300 (§3) |
| | shortest read after that | 50 | |
| | cut R1, R2 to a length | off | bad ends of long reads; the program refuses lengths at which the two reads do not meet |
| **Pairs and quality** | overlap, at least | 10 | VSEARCH's own default; V3–V4 on 2×250 barely overlaps |
| | different letters in the overlap, at most | 10 | VSEARCH's own default; "strong influence on the merging success rate": at 5 the bees lose 16 % of the pairs |
| | merge reads that run past each other | **on** | V4 on 2×300 (§3) |
| | expected errors, at most | 1.0 | the standard criterion |
| | letters N, at most | 0 | |
| **Errors and chimeras** | reads a sequence must have in all samples together (`--minsize`) | 8 | the setting that deletes rare taxa |
| | `--unoise_alpha` | 2.0 | |
| | `--abskew` | 16.0 | a chimera more frequent than 1/16 of a parent stays |
| **Names and what is left out** | support from which a name counts | 0.8 | 0.7–0.8 is the usual range (review §4); at 0.8 no wrong genus on the mocks (§3.3) |
| | leave out chloroplasts and mitochondria | **on** | review §6.3 |
| | leave out what is neither Bacteria nor Archaea | **on** | |
| | leave out ASVs found more often in the negative controls | off | the rule is simple (§7), so the user decides after reading `controls.tsv` |
| | fewest reads of an ASV | 0 | |
| | from what share of a sample's reads, and how many, an ASV counts as present | 0.1 %, 10 | a few stray reads are no finding (§3.2, §3.3); it marks, it deletes nothing |
| **Comparing the samples** | a sample with fewer reads takes no part | 1,000 | |
| | reads drawn from every sample, and how often | as many as the smallest has; 100 times | review §5 — both are reported, drawn and not |
| | permutations of the test of the groups | 999 | all ways are tried instead when they are not more than that |
| | seed of everything drawn at random | 1 | a result that cannot be repeated is not a result; for SINTAX 0 means «no seed» and is refused |
| **Resources** | CPU threads; memory limit (command line) | all but one; none | |

Deliberately **not** offered: 16S copy-number correction (review §5 — the 2018
assessment calls the problem unsolved, and a wrong correction is worse than none) and differential
abundance testing (§7). Later, when somebody needs them: using R1 alone (with ITS), a second chimera check against a reference,
clustering the ASVs at 97 % to compare with older OTU studies (review §2.1), and reads with a barcode or a spacer before the
primer, which the program recognises and refuses today.

---

## 7 · Hardware, time and what is heavy

Measured on a laptop with 16 threads and 7.4 GB of memory for Linux (WSL 2).

| Step | Memory | CPU: 24 published libraries, 1,406,058 pairs (§3.3), another job beside it | By the clock: the bees' eight, 355,468 pairs, 15 threads, nothing else running |
|---|---|---|---|
| looking at the reads, SHA-256 of every file | — | — | 3.4 s |
| cutadapt | under 65 MB | 59 s | 3.3 s with the next line |
| merging, filtering, dereplicating each sample | under 65 MB | 33 s | |
| dereplicating all, UNOISE3, chimeras | under 65 MB at 60,018 different sequences; **grows with their number** | 15 s | 2.2 s |
| **counting** (step 8) | under 65 MB; grows with their number too | **135 s**, about a millisecond for each different sequence | 6.0 s |
| **SINTAX, cut to V3–V4 or V4** | **1,020 or 690 MB** | 110 s for 501 ASVs | 13.3 s for 390 |
| **SINTAX, whole genes** | **4.8 GB**; 3.2 GB without the eukaryotes | 155 s for the same 501 | — |
| tables, diversity, report | 100 MB | — | 1.4 s |
| **the whole analysis** | | | **30 s** |
| converting SILVA 144 and cutting it for both regions, once | 1,020 MB | — | 68 s |

The last column was measured by `tests/runtime/measure_metagenus.py`. So **everything fits on a laptop** when the reference is cut. The
memory was measured on the real reference: invented letters need half as much again.

**A whole MiSeq run**, 20 million pairs, was not measured; what grows with it was, on invented sequences (there): 2.4 million made of the bees' ASVs with one to
five wrong letters, 2,077,173 of them different, are dereplicated in 11 s and 1.5 GB, some 750 bytes for each different one; 100,000 of them are counted in 7 s.
The published libraries have 5 to 17 different sequences to a hundred pairs. So such a run would need 1–3 GB for that step and ten minutes or so
on such a laptop *(estimate; how long UNOISE3 takes with so many is not known)*, a different world from MetaPool's shotgun jobs. A reference that does not
fit into the memory, or files that do not fit on the disk, are refused with the numbers before the work; when the memory runs out during it, Linux ends
the program, and that is said in words. Nothing unfinished is published either way.

### What is risky

- **Packaging cutadapt**: done. cutadapt 5.2 is partly compiled and brings five packages (`dnaio`, `isal`, `zlib-ng`,
  `backports.zstd`, `xopen`). Its authors' six wheels, unpacked into a package with nothing installed, run on the runtime's Python.
  They are compiled for Python 3.12, so a runtime with another Python needs another package.
- **Taxonomy format conversion (§4).** Every database writes headers differently and changes them
  between releases. Getting this wrong produces plausible, wrong names — the worst failure mode in the
  whole tool. The first real file showed it: SILVA 144 has a rank more than SILVA 138 (§4.1). *Risk: high —
  the highest in the tool.* So every header must keep to its form, an unknown form is refused and not guessed, and a package is
  tried on its own sequences. **A real file of GTDB, Greengenes2 or an older SILVA has not been read yet**; the first time somebody
  uses one, what the window says of it should be looked at with care.
- **Diversity statistics written in this project's own code** (the standard library only). Checked number for number against
  numpy and against published examples (§9).
- **The negative-control filter** is the plain rule «found in a larger share of the controls than of the samples», which is
  how decontam's authors describe its prevalence method at the threshold of 0.5; it was not compared with that R package. It is off by default.
  *Risk: moderate: no real negative controls were at hand.*
- **Saying something true about the bee results.** 16S will not resolve the bee symbionts at the level
  the bee literature talks about (review §6.2). The report stops at the genus, says that shares are of reads and not of cells, and has
  a section on what such data cannot tell.

### What is left out

**The fungal (ITS) and eukaryote (18S) modes.** What that saves:

- no «R1 only, do not merge» path, no refusal of truncation, no wide length windows — the 16S route is one
  straight chain with one shape of amplicon. (Read-through is *not* saved: V4 on 2×300 has it too, §3);
- no UNITE and no PR2, so the reference conversion (§4) has to recognise only the 16S families — SILVA,
  GTDB, Greengenes2 — instead of also UNITE's four release variants in two formats and PR2's nine-rank
  scheme with organelle suffixes. **This takes away a good part of the highest risk in the whole tool**;
- no ITSx question, no host-dominance question, no third set of warnings to translate into ten languages.

What it costs: fungi in bee bread, nectar yeasts and *Ascosphaera* are outside it, and
microsporidia stay outside it either way (review §6.4). Adding ITS later is a change to §§2, 3 and 4 only; the
tables, diversity, report, window and record do not move.

Also left out:

- **A phylogenetic tree** (MAFFT + FastTree), and therefore UniFrac and Faith's PD. Bray–Curtis and
  Jaccard are enough for a first paper; the tree is a second engine package.
- **DADA2 as a second engine.** Designed for, not built. For the most conventional route
  this is the thing to add second, and it is a packaging project of its own (§1).
- **Differential abundance** (ANCOM-BC, ALDEx2) — a statistics minefield and a separate decision.
- **Copy-number correction** (review §5).
- **Long reads** (PacBio/Nanopore full-length 16S) — a different route entirely.
- **Pre-trained classifiers.** The reference is converted here (§4).

---

## 8 · The program

It follows MetaCleaner where it can.

- **Start:** `MetaGenus.exe` beside `MetaPool.exe` and `MetaCleaner.exe` in the release folder's root,
  or the button at the left of MetaPool's window; its own icon drawn in code (`gui/icon.py`), its own window.
- **Look and language:** `gui/theme.py` and `gui/widgets.py`, light and dark, the same 10 languages. The frame — the menu at the left, the
  sections, the bar with the main button — is `gui/shell.py`, one for the three programs. What its window shares with MetaCleaner's is
  `gui/program.py`: the connection to Linux, a command that runs, «Stop», the language and the look.
- **Three sections:**
  1. **New analysis.** *Primers and reference*: the pair or primers of the user's own; the reference with its licence and how many
     sequences it has for them; «Prepare reference…» (§4); «Cut it for them» when the reference is not cut for the chosen primers.
     *Samples*: «Add files…», «From folder…» (pairs by their common name, MetaPool's `pair_by_common_name`), «From table…»; name,
     group, run (§2.1) and «negative control» for the chosen rows. After a check each has the share of reads that begin with the
     primers, and the length of its reads. *Settings*: §6. *Save results to*: always `<MetaPool folder>/MetaGenus-results`.
  2. **Reference databases** — the prepared ones: version, primers they are cut for, sequences, licence, size.
  3. **Results** — the finished analyses: reads, how many were kept, ASVs; «Open report», «Open folder».

  What was chosen and typed stays for the next start (`work/genus-window.json`).
- **«Check the reads»**, by itself or before every analysis, looks at a thousand reads among the first 5,000 of each file: can they be read as FASTQ; do the primers stand
  where they should (a wrong pair is the beginner's most common mistake); are there other known primers, letters before the primers, or
  reads that run the other way; can the two reads of a pair meet. Then the memory for the reference, the disk for the work and that of the results, with
  numbers when they are not enough. What is wrong is said in words, with the names of the samples, and the analysis does not begin; when other
  samples are in order, it says how many. It also warns when there is no negative control, or when groups and runs cannot be told apart. A
  negative control without reads, or with foreign ones, is usual and holds nothing up.
- **While it runs:** nothing is published until all is done; «Stop», a closed window or a full disk leave nothing; what a killed analysis left is
  deleted by the next one. Files that change while they are read are noticed. When OneDrive or an antivirus holds a file of the finished
  results, the program waits for a minute, for Windows does not rename their folder then. One reference is prepared at a time.
- **Command line:** `tools\MetaGenus-cli.cmd`, inside Linux `metagenus`: `info`, `primers`, `references`, `prepare-reference`, `cut-reference`, `check`,
  `run`. Exit codes as MetaCleaner's: `0` done, `1` error, `2` refused or stopped by the window, `130` Ctrl+C.
- **Code:** `src/metapool/genus/`: `primers`, `reference` (§4), `route` (§3), `tables` (§5), `diversity`, `analysis` (the checks before, the whole run,
  publishing), `report`, `samples` (the table), `tools` (the two packages), `words` (texts in the language of the window), `cli`, `gui`.
- **Linux packages:** `tools/vsearch/vsearch-2.33.0-linux-ubuntu24-v1` (the program, the glibc loader and libraries, the source, by
  `scripts/build_vsearch.py`) and `tools/cutadapt/cutadapt-5.2-cp312-linux-v1` (`scripts/build_cutadapt.py`), both with the SHA-256 of every file; both
  are in the Linux packages. VSEARCH is dual GPL-3/BSD-2, so the GPL-3 text and the source travel with it exactly as Bowtie2's do, and both run as separate
  processes.
- **Later:** «From MetaCleaner…»; an earlier analysis opened again with its samples and settings; a sample of several lanes joined by the program.

---

## 9 · Checks

Nothing is called passed until it has run.

| What | How | State |
|---|---|---|
| The route itself | invented communities, steps 2–9 (§3.2); published mocks and bees, steps 1–9 (§3.3) | passed, before there was a program |
| **The program on published reads** (`tests/runtime/check_metagenus.py`, 153 checks with the lines below) | the bees and the two mocks of §3.3 through `metagenus run`: the ASVs, the chimeras and their counts are byte for byte those of §3.3; `commands.sh` by hand gives files with the SHA-256 of `run.json`; every number of the tables, the page and the Krona chart is counted again by other code, which sees each of ten single changes | passed |
| The same reads given otherwise (there) | both directions; primers cut off before; one merged file for a sample; the user's own primers; negative controls, also empty ones; names with blanks, quotes and Cyrillic; 1 and 15 threads; a database that has species; a length given for R1 alone | passed |
| Stopped and refused (there) | Ctrl+C, `kill`, a closed terminal, the window's stop and `kill -9` at every stage, a program killed under it, three analyses at once; damaged, shifted, old, foreign and changed files, a changed reference or program, too little memory and disk | passed |
| The reference (there) | every name and every letter of the whole of SILVA 144, and every sequence that has both primers letter for letter; damaged files refused | passed |
| The names from the cut beside those from the whole genes (there, `whole-genes/`) | the ASVs of the published libraries | passed: never another genus |
| The statistics (`tests/runtime/check_metagenus_statistics.py`) | against numpy, exact fractions, every permutation one by one, and the published values of scikit-bio's tests (vegan) | passed, 9 checks |
| The window (`tests/packaging/check_metagenus_window.py`) | through its own `wsl.exe`: a reference prepared and cut, the bees added, checked, analysed (the same bytes), stopped, closed in the middle, opened again; a file of the results held by another program | passed, 24 checks |
| In the release folders | the launchers of a Windows folder; the archive for Linux installed, refused, repaired and updated; there, on Linux itself, 96 of the checks above and the window | passed |
| The release's own rehearsals | the Windows installer, the update of an installed version, which brings the two programs, and the window on the updated system; a disk carried to another PC with its references (`update_rehearsal.sh`, `attach_rehearsal.sh`) | passed |
| Unit tests | every known form of headers, the sums of the tables, the settings, the texts in ten languages, the window without Linux | pass |
| Against the field's route | the same samples through nf-core/ampliseq or QIIME 2, once | **not done. This is the check that tells whether route A costs anything** |
| Another pair of eyes | a review by somebody who did not write it | not done |
| Reads of a study of our own | the core bee taxa of review §6.1; the share of chloroplasts and mitochondria (review §6.3); real negative controls | not done: there are none yet |

---

## 10 · What to settle before the reads are made

1. **Which primers?** The whole analysis depends on them (review §1), and they cannot be guessed from the
   files — they are in the library-preparation protocol or the sequencing provider's report.
2. **Will negative controls be sequenced?** Without them what came from the reagents cannot be told from what was in the samples
   (review §5), and a reviewer will ask.
