# MetaGenus — design

**MetaGenus** analyses **amplicon (metabarcoding)** data of three markers: the 16S gene, for bacteria and archaea; the ITS region,
for fungi; the 18S gene, for eukaryotes in general. It is a third program beside
MetaPool and MetaCleaner — its own icon, window and command line, in the same folder, in the same Linux
system (WSL, or the computer's own Linux). The name, like «MetaPool» and «MetaCleaner», is
**never translated**.

How to use the program is in [metagenus.md](metagenus.md). The field review this design rests on is
[amplicon_review.md](amplicon_review.md): «review §4.1» points there, a plain «§4» to a section of this document.

**What is built: one route for the three markers** — the engine packages, the reference, the route, the tables, the
report, the command line, the window, its place in the release folders. For the 16S the route was checked before there was a program:
from the merging on, on invented communities (§3.2), and whole, on published reads, mock communities of
known composition and guts of honey bees (§3.3). The program is checked against that and against the same commands by hand
(§9). The ITS and the 18S are checked on invented communities made of real genes (§3.4) and, with the real files of UNITE and PR2, on published
mixtures of 19 fungi and of 12 algae whose sequences are known (§3.5). **Not done: reads of a study of our own, the same reads through another route
of the field, a review by somebody who did not write it.** A number marked *(estimate)* was not measured.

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
- **No phylogenetic tree**, so no UniFrac and no Faith's PD (§7).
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

## 2 · The three genes

The marker decides the recipe, not a parameter (review §3). The route is one; what differs from one gene to another stands in one place,
`genus/genes.py`, and in the pair of primers.

| | **Bacteria and archaea (16S)** | **Fungi (ITS)** | **Eukaryotes (18S)** |
|---|---|---|---|
| Primers | six pairs, below | four for the ITS1, six for the ITS2, one for both | two for the V4, two for the V9, one for V8–V9 |
| Length of a merged read | nearly one: a narrow window | differs from one fungus to the next: a wide window, a length within it is no error | nearly one in most groups, much longer in some |
| The ends of the reads | nothing to do | pieces of the genes beside the region: ITSx cuts them off (§3.4) | nothing to do |
| Reference | SILVA, GTDB, Greengenes2, cut to the primers | UNITE, whole: most of its sequences have no part of the genes where the primers stand | PR2, cut to the primers |
| Names | domain to genus | kingdom to **species** (§3.4) | PR2's own ranks, domain to genus |
| Leaves by its name, usually | chloroplasts and mitochondria (review §6.3); what is neither Bacteria nor Archaea | what is no fungus: the ITS of a plant is copied too | the genes of plastids, mitochondria and nucleomorphs, which PR2 marks; what is no eukaryote |
| The host | its mitochondria leave | a plant leaves | is a eukaryote too and may be most of the reads: «leave out the ASVs with one of these names» (§6) |

A cut of the reads to one length, usual for the 16S in other programs, is off for all three. In the ITS it takes nothing away from the short regions
here, for the reads are merged and not compared as they are; but the longer ones do not meet any more, and the check before an analysis says from
which length on.

The pairs (`genus/primers.py`; the letters and where they come from: review §1.1–1.3), and the window for a merged read. It is chosen from what lies between
the same primers in SILVA 144 (16S), in the eukaryotes of PR2 5.1.1 (18S) and in the fungi of UNITE of 20.11.2026: at least 99 of 100 sequences are within it.

| Pair | Region | Letters between the primers |
|---|---|---|
| 341F/805R | V3–V4 | 350–480 |
| 515F/806R, today's and that of 2011 | V4 | 200–300 |
| 27F/338R | V1–V2 | 230–400 |
| 515F/926R | V4–V5 | 320–430 |
| 799F/1193R | V5–V7 | 330–440 |
| TAReuk454FWD1/TAReukREV3; 528F/706R | V4 of the 18S | 200–700; 130–630 |
| 1391F/EukBr, 1389F/1510R | V9 of the 18S | 70–240 |
| V8f/1510r | V8–V9 of the 18S | 200–600 |
| ITS1F/ITS2, ITS5/ITS2, ITS1/ITS2, BITS/B58S3 | ITS1 | 100–700, 90–700, 70–700, 50–650 |
| ITS3/ITS4; gITS7, fITS7 or ITS86F with ITS4 | ITS2 | 190–800; 140–750 |
| 5.8S-Fun/ITS4-Fun; ITS3-KYO2/ITS4-KYO3 | ITS2 | 200–800; 190–850 |
| ITS1F/ITS4 | ITS1, the 5.8S gene, ITS2 | 350–1,500 |

**A pair whose reads cannot meet is no error of the reads**, and a window does not show it. So with each of these pairs of the ITS and the 18S stands the length that few organisms go beyond (two in a hundred or fewer;
in the ITS1 and the ITS2 baker's yeast is within it). When the reads are too short to span that, the check before an analysis says from which length on the pairs are lost, and after the analysis the report names the
samples in which a quarter of the pairs or more could not be merged.

**Primers of your own** need both sequences and the shortest and the longest length between them, and for the ITS also which of its regions
they copy and whether they stand at the ends of it. The gene is that of the reference; a reference of a gene is cut for them as for the known
ones. They keep the program from being a fixed list, but only for these three markers: no other gene was tried.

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
     only for the ITS, these are whole.fa and
     itsx    --region ITS2 --forward FWD --reverse REV --shortest 50 --threads N  whole.fa samples.fa
  5  vsearch --derep_fulllength samples.fa --sizein --sizeout --fasta_width 0 --output unique.fa
  6  vsearch --cluster_unoise unique.fa --minsize 8 --unoise_alpha 2.0
               --sizein --sizeout --fasta_width 0 --relabel ASV --centroids denoised.fa
  7  vsearch --uchime3_denovo denoised.fa --abskew 16.0 --sizein --sizeout --fasta_width 0
               --nonchimeras asv.fa --chimeras chimeras.fa
  8  vsearch --usearch_global samples.fa --db <asv.fa and chimeras.fa together> --id 0.97
               --sizein --otutabout table.tsv          (then the rows of the chimeras are left out)
  9  vsearch --sintax asv.fa --db <the reference cut to the primers> --sintax_cutoff 0.8
               --sintax_random --randseed 1 --tabbedout names.tsv       (then its lines are sorted)
     only for the ITS:
     vsearch --usearch_global asv.fa --db <the reference> --id 0.8 --query_cov 0.9 --maxaccepts 100 --maxrejects 500 --top_hits_only
               --output_no_hits --notrunclabels --userfields query+target+ids+alnlen --userout near.tsv      (sorted too)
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
- **Pairs whose two reads cannot meet are lost** at step 2 and counted there: long regions of the ITS, and with reads of 2×150 most of them. Some
  studies take the first read alone instead (review §3): that needs a region cut at one end only, which is another sequence of the same fungus. In one comparison on a real mixture the forward
  reads alone found somewhat more (§3.4). It is not offered. The other way of the field, to join the two reads end to end, was tried on published mixtures and left out (§3.5).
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

### 3.4 · The ITS and the 18S

**The ITS region is cut out of the reads before they are compared.** Its primers stand in the genes beside it, so every read has a piece of the 18S, the
5.8S or the 28S at its ends. These pieces hardly differ between species, their errors disturb the comparison, and a chimera joined inside one can hardly
be seen: the field's guide asks to remove them (Tedersoo et al. 2022, Mol. Ecol. 31:2769, §5.1). What it gains in numbers is not settled: against forward reads left as they are, joined reads
cut to the region had a sensitivity 12.7 % higher in communities made in a computer and 6.6 % lower in a real mixture of 189 strains (Tosadori and Bosch 2026, Web Ecol. 26:47). So it is on by
default, and a setting.
It is done by ITSx 1.1.3 with HMMER 3.4, the program of the field, unchanged; `native/itsx/run_itsx.py` runs it, because of what it showed:

- **An answer depended on the neighbours in the file.** ITSx asks HMMER for an E-value, and that grows with the number of sequences. Of 600 sequences 19 were found
  in files of 50 and lost in one of 600: a fungus would be found in a shallow sample and lost in a deep one. HMMER is told one number always, 10,000, that of the
  largest file ITSx makes itself; no answer changed any more.
- **What is left of a gene behind its primer is too short to be known**: 11 letters of the 18S behind ITS1, 30 of the 5.8S before ITS2. So the primers
  are put back for the search, and no letter of them comes into the answer.
- **It fails without saying so**: a «FATAL ERROR» ends with exit code 0, and on a full disk it finds less and says nothing. So its last words are read, the number
  of sequences it counted is compared with ours, and the free room is looked at before and after every run.
- **Both ends must be found.** A read without them, or with a shorter region than 50 letters, leaves here and is counted (`reads.tsv`, `filters.tsv`).
- Equal sequences are looked at once. ITSx keeps in memory all that HMMER says, so it gets 2,000 at a time, as many parts at once as there are threads. Its models
  are those of fungi; other eukaryotes are found when they are like enough, and leave by their names.
- **It is the slow step, so it is asked for the frequent sequences**, those with 8 reads or more (fewer cannot become an ASV by themselves). Nearly all different sequences of a library are rare ones with an error. ITSx looks at
  nothing but the ends of the genes beside the region, and those hardly differ from fungus to fungus; so the pieces that it found beside the frequent sequences are kept, up to 1,000 of each gene. A rarer sequence that begins and ends with
  such pieces, but for two letters at most and none of the six next to the region, is cut where the genes end there. For every other one ITSx is asked too. What that changes was measured (§3.5): a letter more or less
  at the end of one rare sequence in a thousand, and none lost.

Primers that stand at the ends of the region itself (BITS/B58S3) leave nothing of the genes in the reads, and go without ITSx.

**A species of a fungus has a name, under two conditions.** The ITS is the barcode of fungi, but SINTAX alone is sure of a neighbour when the right species is not
in the database (§3.2: 31 of 31). So a species counts when SINTAX accepts it **and** a nearest sequence of the reference is of that same species and at least
98.5 % the same as the ASV. Of several that are equally near one is enough, for SINTAX draws among them. `taxonomy.tsv` has the likeness of every ASV, whose it is, and how many species are as near: the letters
that are the same of the length of the alignment, cut and not rounded to two digits (VSEARCH itself prints one, and 129 letters of 131, 98.47 %, would pass). The number is
the strictest of those by which fungal sequences are grouped into species, 97, 98 and 98.5 % (Tedersoo et al. 2022, §5.2), and a setting; what it does with fungi whose species is not in UNITE is in §3.5.
And many close relatives among moulds and pathogens have one ITS or differ by a few letters (there), so a name can be one of several: the report says so.

**A sequence that is called a fungus and nothing more names nothing, and takes votes.** UNITE has 10,592 whose only name is «Fungi» and 6,388 of no known kingdom, and some are as near to a well known fungus as its own sequences are. SINTAX
draws words of the ASV and lets the most alike sequence vote each time; votes for a sequence without a genus are lost to the genus. In a mixture of known fungi *Alternaria*, *Naganishia* and *Rhizoctonia* came out as
«Fungi». So such sequences are left out when a reference of the ITS is prepared, and `reference.json` and the window say how many. One that is called a plant and nothing more stays: by it other plants are known for no fungi.

**How long the 18S is, and where it ends**, from the 247,096 eukaryotes of SILVA 144:

- V4: 120,224 have both primers letter for letter, 99.6 % of them with 200–600 letters between. 6.9 % have more than 446, the most that two reads of 250 can
  span, and 1.8 % more than 500. These are whole groups and not errors, so the check says that they are lost.
- V9: the reverse primer stands at the very end of the gene, and many entries end before it. Of 154,370 with the forward primer 105,000 have enough letters of the
  reverse one for cutadapt; 17,000 more have the twelve letters right before its place, `GTCGTAACAAGG`, and end there. These are cut at the same place and
  kept; how many they are stands in `reference.json`.

**What was checked**: communities made of real genes, sequenced as pairs with errors, chimeras and foreign reads: the fungi of ITSx's own examples with ITS1, ITS2 and the whole ITS
and with six pairs of primers, eukaryotes of SILVA 144 with V4 and V9, genes of organelles and bacteria among them. Every sequence that was put in is found with its genus, a plant and what is no ITS
leave under their own reasons, a fungus whose species is not in the reference gets no species, and all is equal to the commands by hand (§9). It shows that the program does what
is written here, not how well the names are right: that is the next section.

### 3.5 · Published mixtures and the real databases, 31.12.2026

`tests/runtime/check_metagenus_mixtures.py` runs the program on 103 published MiSeq libraries of mixtures whose members' sequences are published too, with the whole files of UNITE (release of 20.11.2026, all eukaryotes) and
PR2 (5.1.1):

- **19 fungi** ([Bakker 2018, Mol Ecol Resour](https://doi.org/10.1111/1755-0998.12760)): one set of libraries with the ITS1 between BITS and B58S3, reads of 2×200, and one that holds ITS1F/ITS2 and ITS3-KYO2/ITS4-KYO3 in every library, reads of 2×250;
  an even mixture and two uneven ones, and negative controls. The letters of the members' regions are those of [THAPBI PICT's analysis of the same reads](https://thapbi-pict.readthedocs.io/en/stable/examples/fungal_mock/).
- **12 algae** ([Bradley et al. 2016, Appl Environ Microbiol](https://pmc.ncbi.nlm.nih.gov/articles/PMC5038042/)): seven mixtures of plasmids, from freshwater algae alone (MC1) to marine ones alone (MC7), by V4 and by V8–V9, reads of 2×250.

| | ITS1, BITS/B58S3 | ITS1, ITS1F/ITS2 | ITS2, KYO primers | 18S V4 | 18S V8–V9 |
|---|---|---|---|---|---|
| Libraries, of them negative controls | 31, 4 | 30, 3 | the same 30 | 21 | 21 |
| Pairs | 1,067,857 | 1,397,742 | the same | 953,564 | 756,619 |
| Pairs kept | 911,583 | 986,733 | 322,848 | 416,335 | 449,519 |
| ASVs | 37 | 23 | 19 | 30 | 37 |
| **Members found, letter for letter** | **16 of 19** | **19 of 19** | **16 of 19** | **10 of 12** | **12 of 12** |
| Kept reads with a member's own letters | 99.2 % | 99.7 % | 100 % | 98.1 % | 99.8 % |
| Kept reads like no member | 0.75 % | 0.01 % | none | 0.05 % | 0.17 % |
| Kept reads with a genus, a species | 93 %, 26 % | 91 %, 21 % | 75 %, 14 % | 90 % | 91 % |
| A member under a name that is not its own | none | none | none | none | none |

**What was not found, and why.** Too long for the reads: baker's yeast with BITS/B58S3 (367 letters; the reads of these libraries span 343 to 354), and with the KYO primers *Chytriomyces* (514), *Ustilago* (501) and *Rhizomucor* (456). The check before
the analysis said from which length on. Hardly copied: *Ustilago* and *Chytriomyces* by BITS/B58S3, 9 and 14 pairs of a million. In the V4 *Prymnesium* and *Isochrysis*: the reverse primer does not fit them,
as the paper says.

**Whose name it is.** A name of a species in UNITE is that of the sequence which stands for a *species hypothesis*, a group of near sequences. So *Podila verticillata* is called *Podila humilis* here, and
*Claviceps purpurea* NRRL 37641 is *Claviceps paspali* by its ITS2, whose letters are the same. *Trebouxia* sp. (KU900219) is *Asterochloris* in both regions of the 18S: at least ten named species of that genus have the same letters in PR2. And one
sequence in UNITE stands under *Lycoperdon* with the ITS2 of a *Podila* (UDB03152082): the ITS2 of the mixture's *Podila* has no name below «Fungi» for it, though its nearest sequence is right. So the report and the guide send the
reader of a species to the column `nearest`.

**Shares of reads are not shares of organisms.** The marine algae have 0.03 % of the reads or less in MC1 and 99.9 in MC7, and grow from mixture to mixture. But in the mixture of fungi made to be even *Alternaria* has 14–28 % of the
reads instead of 5, and baker's yeast by ITS1F/ITS2 0.2 % at most; in the even one of algae *Nannochloropsis* has 1 % and *Heterocapsa* 12–14 instead of 8. That is what the copying and the length do before any program sees the reads.

**How sure a name is when the fungus is not in UNITE.** UNITE's own fungi were named with the rest of UNITE after every sequence of their species, of their genus or of their family had been taken out of it: 1,000 species, 250 genera
and 60 families, at a support of 0.8. Right and wrong names, in per cent of the sequences:

| Taken out | By | Family | Genus | Species | the same with the 98.5 % |
|---|---|---|---|---|---|
| the species | ITS1 | 69.0 right, 2.8 wrong | 53.2 right, 5.2 wrong | 17.1 wrong | 3.6 wrong |
| | ITS2 | 72.3 right, 2.8 wrong | 54.1 right, 5.0 wrong | 17.7 wrong | 3.8 wrong |
| the genus | ITS1 | 22.5 right, 7.2 wrong | 12.5 wrong | 6.0 wrong | 0.9 wrong |
| | ITS2 | 27.1 right, 6.8 wrong | 11.1 wrong | 4.9 wrong | 0.2 wrong |
| the family | ITS1 | 3.3 wrong | 4.4 wrong | 2.8 wrong | 0.3 wrong |
| | ITS2 | 8.4 wrong | 9.6 wrong | 5.3 wrong | none |

So a fungus of a genus that UNITE lacks gets another genus in one case of eight or nine, and a wrong species is rare only because of the 98.5 %: with 97 % it would be 7, with 99 % 2–3. Fungi whose sequence is there, or one with 7 other letters of a
thousand, had their genus in 98–99 of 100 and a wrong one in none. Without the rule on nameless sequences (§3.4) the genus is right about one time less in a hundred, and the phylum of an unknown family in 32–37 instead of 47–50.

**What was tried and left out**, for it gave no more right names for the same number of wrong ones than a lower support gives: a sequence of UNITE leaves when a near one is named further (at 95, 97 and 98.5 %); the genus needs a least likeness too (at 90 %
44.8 right and 9.3 wrong by the ITS1, instead of 53.2 and 12.5); the kingdom is that of the nearest sequence; only names on which the nearest sequences agree.

**Reads that do not meet are not joined end to end.** FROGS does that for the ITS, with a hundred N between them ([Bernard et al. 2021, Brief Bioinform](https://academic.oup.com/bib/article/22/6/bbab318/6354026)). It was tried here on all five sets, both reads cut to
several lengths. It brings the yeast back in the libraries with BITS/B58S3, 27,000–30,000 reads letter for letter, but with a dozen false variants beside it whatever the lengths, 61–84 ASVs instead of 37: the ends of the reads have errors of a kind that repeats itself, and it is the overlap of
the two reads that takes such errors out. In the other four it finds no member more, only second copies of those that are there: 12 of 35 ASVs by ITS1F/ITS2, 25 of 42 in the V4. So the program says what is lost and joins nothing.

**What the shorter way of ITSx changes** (§3.4), beside ITSx asked for every sequence: 35,197 sequences of the libraries with ITS1F/ITS2 and with the KYO primers, of which it was asked for 3,310: 35,161 have the same region, 32 have a letter more or
less at an end, one has two and one seven, and two have no region either way. And 11,600 rare sequences with errors, made of UNITE's of all kingdoms: 10,132 the same, 98 with a letter more or less (86 of them with the pair ITS1/ITS2, most of them plants), 8 with
more than that at one end, 22 found only so, 1,340 in neither way. None was lost, and the frequent ones are ITSx's own answers.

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
   names; UNITE's general release); PR2's own, `taxo_long`; and a file in SINTAX's form already (UNITE's release for UTAX and SINTAX). The first names say which
   gene it is of, and a reference of one gene is not taken for primers of another. **Every header of the file must keep to the form**, or the file is refused with that header. For
   any other form the user is shown the first header and types what each field is. SILVA 144, UNITE's release of 20.11.2026 and PR2 5.1.1 were tried on their real files (§4.1, §4.2);
   the others on invented headers written like theirs.
3. Fillers in the place of a name (`Incertae Sedis`, `uncultured …`, `unknown …`; PR2's `Dinophyceae_X`; UNITE's `Ascomycota_cls_Incertae_sedis` and
   `Alternaria_sp`) are left out and noted, and so is the name the depositor gave (§4.1). An aligned file, a sequence that is there twice and other letters than those of DNA and RNA are refused.
4. **The package is tried**: 200 of its own sequences are named with it, and their own genus must come back, or none. A conversion that shifts the
   ranks shows here.
5. Every analysis checks the SHA-256 of the file it uses, before and after, and refuses on a mismatch. The reference's name, version, source, licence and
   citation are in the report and in `run.json`.
   **[Licences](amplicon_review.md#41--the-reference-databases): SILVA is CC BY 4.0 (academic and commercial, with attribution).**
   For any other database MetaGenus records what the user declares. It redistributes none of them.

An analysis has one reference: the taxonomies of two are mutually inconsistent (review §4.1).

**A rank is known by its name, not by its letter.** SINTAX writes a rank as one letter, and VSEARCH takes nine of them in one order, `d k p c o f g s t`, whatever they are
called; with `k` before `d` in a file it exchanges the two names without a word. PR2 has nine ranks that are not those of bacteria (domain, supergroup, division,
subdivision, class, order, family, genus, species). All nine are kept, under VSEARCH's letters in VSEARCH's order, `reference.json` says which rank each letter is here, and the
tables, the page and the window show PR2's words.

**A reference of the ITS is compared whole.** To cut it for the primers would lose most of it, for its sequences seldom hold the genes in which these stand. And it should
hold more than fungi: from a reference of fungi alone SINTAX has no other answer, and a plant's ITS was called a fungus with a support of 1.00. MetaGenus says so when it is
given one.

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

### 4.2 · UNITE and PR2 as their files really are

Both were read whole on 31.12.2026: `utax_reference_dataset_all_20.11.2026.fasta.gz`, 287,095 sequences, and `pr2_version_5.1.1_SSU_taxo_long.fasta.gz`, 240,201.

- **UNITE writes a kingdom behind the letter of the domain**: `tax=d:Fungi,p:Ascomycota,…`. The names are right and the letter is not; here it is `k`, a kingdom. Where a rank is not known the header leaves it out, or
  has `Agaricales_fam_Incertae_sedis` in its place, which is no name.
- **A sequence stands for a species hypothesis** (`SH1198618.10FU`), about one for each: near relatives have one sequence and one name there (§3.5). Of the 185,347 of fungi 10,592 are called «Fungi» and nothing more; 6,388 others are of
  no known kingdom, and 1,607 are called a plant, an animal or another kingdom alone.
- **PR2 has files in several forms.** In the one for UTAX two of its ranks are joined into one name, so it is refused, and the window asks for `taxo_long`. That has 13 fields; the nine names are followed for
  the genes of organelles by a mark, `:plas`, `:mito`, `:nucl`, `:apic` or `:chro`.
- **PR2 has cut introns out of 10,042 sequences** (their number ends with UC), 9,484 of them of Ascomycota, and in some 6,200 of these a part of the V4 went with them: less than 200 letters are left between the primers of the V4 where relatives have 380. The
  shortest length of the pair keeps them out of the cut for the V4.
- **The end of the gene is there for few.** Of 223,210 genes of a cell's own nucleus 132,494 have the forward primer of the V9 letter for letter, 22,712 of these the reverse one too, and 50,779 end between the last letters before it and the primer
  itself. These are cut at the same place (§3.4); 59,003 end sooner and cannot be used for it.

---

## 5 · What comes out

One folder per analysis, `MetaGenus-results/<name>_<date-time>/`, published only when the analysis is
complete. The tables are in English, for they go into papers and other programs; the report is in the language of the window.

| File | What it is |
|---|---|
| `asv.fasta` | the sequences of the ASVs kept |
| `asv_table.tsv` | reads: ASVs × samples, with the path of names |
| `taxonomy.tsv` | every ASV, those taken out too and why: every rank with its support, the name that counts, the best name below the support (§3.3), its reads, in how many samples it has reads and in how many it counts as present, the database; a species is marked «not confirmed» (§3.2), but for the ITS, where the nearest sequence and its likeness stand beside it (§3.4) |
| `taxa/<rank>_reads.tsv`, `…_percent.tsv` | the same by phylum, class, order, family, genus, for the ITS species too, for the 18S by PR2's ranks. What has no name at a rank stands under the last name it has |
| **`reads.tsv`** | **per sample: reads → with primers → merged → good → (with the ITS region) → in ASVs → kept**, and how many ASVs. The first table a reviewer reads (review §5) |
| `filters.tsv` | the same reads by the reason why they left: no primers, too short, not merged, poor, no ITS region, too rare to be told from errors, chimeras, chloroplasts, mitochondria, other domains, names that were to be left out, controls, few reads. The rows add up to the reads of the files |
| `controls.tsv` | with negative controls: every ASV found in them, beside what the samples have of it (review §5) |
| `alpha.tsv` | observed ASVs, Shannon, Simpson, evenness — at one depth for all, and of all reads. **No Chao1 or ACE**: invalid on ASVs (review §2.1) |
| `beta/` | from three samples on: Bray–Curtis and Jaccard distances, the axes of a PCoA, and the PERMANOVA of the groups the user named |
| `rarefaction.tsv` | the curve of every sample: how many ASVs are expected at fewer reads |
| `samples.tsv` | the samples as they were given; the window and the command line read it again |
| `report.html` | one page, no internet needed: the organisms per sample by rank, where the reads went, diversity, the heatmap and the map of the samples, the controls, the ASVs, how it was done, what to cite, and what such data cannot tell |
| `krona.html` | the organisms of every sample as a Krona chart (`--no-krona` leaves it out) |
| `run.json` | the record: the settings and which are not usual, every command, version and SHA-256, the reference, the reads after each step, time and memory of each command, the SHA-256 of the results |
| `commands.sh` | the commands of cutadapt, VSEARCH and ITSx, to be run by hand in an empty folder: they leave files with the SHA-256 of `run.json` |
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
| **ITS region** (ITS) | cut off what the reads have of the genes beside it | **on** | §3.4; off for reads that were cut already |
| | shortest region | 50 | |
| **Errors and chimeras** | reads a sequence must have in all samples together (`--minsize`) | 8 | the setting that deletes rare taxa |
| | `--unoise_alpha` | 2.0 | |
| | `--abskew` | 16.0 | a chimera more frequent than 1/16 of a parent stays |
| **Names and what is left out** | support from which a name counts | 0.8 | 0.7–0.8 is the usual range (review §4); at 0.8 no wrong genus on the mocks (§3.3) |
| | how like a sequence of its species an ASV must be (ITS) | 98.5 % | §3.4; 0 for no species |
| | leave out chloroplasts and mitochondria (16S, 18S) | **on** | review §6.3 |
| | leave out what is neither Bacteria nor Archaea; no fungus; no eukaryote | **on** | |
| | leave out the ASVs with one of these names | none | the host's own gene in the 18S, `Metazoa` or a smaller group; a known contaminant. Any rank; what no ASV is called is said in the report |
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
abundance testing (§7). Later, when somebody needs them: using R1 alone (with ITS, §3), a second chimera check against a reference,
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
| **ITSx**, for the ITS alone | up to 120 MB for each thread | not of these reads: 9 ms for a sequence that ITSx is asked for (ITS1), 24 (ITS2), 59 (both with the 5.8S); see below | — |
| **SINTAX, cut to V3–V4 or V4** | **1,020 or 690 MB** | 110 s for 501 ASVs | 13.3 s for 390 |
| **SINTAX, whole genes** | **4.8 GB**; 3.2 GB without the eukaryotes | 155 s for the same 501 | — |
| tables, diversity, report | 100 MB | — | 1.4 s |
| **the whole analysis** | | | **30 s** |
| converting SILVA 144 and cutting it for both regions, once | 1,020 MB | — | 68 s |

The last column was measured by `tests/runtime/measure_metagenus.py`. So **everything fits on a laptop** when the reference is cut. The
memory was measured on the real reference: invented letters need half as much again.

**A whole MiSeq run**, 20 million pairs, was not measured; what grows with it was, on invented sequences (there): 2.4 million made of the bees' ASVs with one to
five wrong letters, 2,077,173 of them different, are dereplicated in 11 s and 1.5 GB, some 750 bytes for each different one; 100,000 of them are counted in 7 s.
The published 16S libraries have 5 to 17 different sequences to a hundred pairs. So such a run would need 1–3 GB for that step and ten minutes or so
on such a laptop *(estimate; how long UNOISE3 takes with so many is not known)*, a different world from MetaPool's shotgun jobs. A reference that does not
fit into the memory, or files that do not fit on the disk, are refused with the numbers before the work; when the memory runs out during it, Linux ends
the program, and that is said in words. Nothing unfinished is published either way.

**The ITS takes longer**, for ITSx is slow; it is asked for the frequent sequences and for those that are like none of them (§3.4). The 30 libraries of fungi of §3.5, 1,397,742 pairs, took 61 s by the ITS1 and 95 s by the ITS2 on 15 threads with nothing else running. ITSx's step was 24 s of
the first (155,498 different sequences, 8,064 of them given to ITSx) and 65 s of the second (100,375 and 10,047). For a run of 20 million pairs that step would take a quarter of an hour or less *(estimate)*. While it works it writes 7 to 23 KB to the disk for a
sequence that it is asked for, which the check before counts in.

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
- **The databases' own mistakes.** A sequence that stands under a wrong name in UNITE gives an ASV that name, or takes the right one away (§3.5). No check of ours finds that. The report shows the nearest sequence beside the name.
- **Diversity statistics written in this project's own code** (the standard library only). Checked number for number against
  numpy and against published examples (§9).
- **The negative-control filter** is the plain rule «found in a larger share of the controls than of the samples», which is
  how decontam's authors describe its prevalence method at the threshold of 0.5; it was not compared with that R package. It is off by default.
  *Risk: moderate: no real negative controls were at hand.*
- **Saying something true about the bee results.** 16S will not resolve the bee symbionts at the level
  the bee literature talks about (review §6.2). The report stops at the genus, says that shares are of reads and not of cells, and has
  a section on what such data cannot tell.

### What is left out

- **R1 alone** where the two reads of a pair cannot meet (§3).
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
  1. **New analysis.** *Gene, primers and reference*: bacteria, fungi or eukaryotes, which changes the primers, the references and the settings below; the pair or primers of the user's own; the reference with its licence and how many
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
- **Code:** `src/metapool/genus/`: `genes` (what differs between the three, §2), `primers`, `reference` (§4), `route` (§3), `tables` (§5), `diversity`, `analysis` (the checks before, the whole run,
  publishing), `report`, `samples` (the table), `tools` (the packages), `words` (texts in the language of the window), `cli`, `gui`.
- **Linux packages:** `tools/vsearch/vsearch-2.33.0-linux-ubuntu24-v1` (the program, the glibc loader and libraries, the source, by
  `scripts/build_vsearch.py`), `tools/cutadapt/cutadapt-5.2-cp312-linux-v1` (`scripts/build_cutadapt.py`) and
  `tools/itsx/itsx-1.1.3-hmmer-3.4-linux-ubuntu24-v1` (ITSx's script and models, HMMER's hmmsearch, our runner; `scripts/build_itsx.py`), all with the SHA-256 of every file; they
  are in the Linux packages. VSEARCH is dual GPL-3/BSD-2, so the GPL-3 text and the source travel with it exactly as Bowtie2's do; ITSx is GPL-3, a script, which is its own source, and
  HMMER is BSD. All run as separate processes. ITSx is written in Perl and takes that of the system; where there is none, the check before an analysis of the ITS says so.
- **Later:** «From MetaCleaner…»; an earlier analysis opened again with its samples and settings; a sample of several lanes joined by the program.

---

## 9 · Checks

Nothing is called passed until it has run.

| What | How | State |
|---|---|---|
| The route itself | invented communities, steps 2–9 (§3.2); published mocks and bees, steps 1–9 (§3.3) | passed, before there was a program |
| **The program on published reads** (`tests/runtime/check_metagenus.py`, with the lines below) | the bees and the two mocks of §3.3 through `metagenus run`: the ASVs, the chimeras and their counts are byte for byte those of §3.3; `commands.sh` by hand gives files with the SHA-256 of `run.json`; every number of the tables, the page and the Krona chart is counted again by other code, which sees each of ten single changes | passed |
| The same reads given otherwise (there) | both directions; primers cut off before; one merged file for a sample; the user's own primers; negative controls, also empty ones; names with blanks, quotes and Cyrillic; 1 and 15 threads; a database that has species; a length given for R1 alone | passed |
| **The ITS and the 18S** (there) | communities of real genes (§3.4) with ITS1, ITS2, the whole ITS, V4 and V9: every ASV, its count and its name; the same regions and counts as when ITSx is asked for every sequence; the reads without a region; species that are named and that are not, two species with the same letters; nameless sequences; genes of organelles and bacteria; names that are to be left out; the ranks of PR2; a reference made by an earlier version | passed |
| **Published mixtures** (`tests/runtime/check_metagenus_mixtures.py`) | 19 fungi and 12 algae whose sequences are known, five sets of libraries, the whole files of UNITE and PR2 (§3.5): every member that is copied and spanned, letter for letter; no member under another's name; the shares along the seven mixtures of algae; `commands.sh` by hand and every number again | passed, 32 checks |
| Chance cases (`tests/runtime/check_random_genus.py`) | samples, settings, primers and genes drawn at random, some stopped and gone on with: equal to `commands.sh`, every number again | passed |
| ITSx's package (`scripts/build_itsx.py`) | its own answers on ITSx's examples, alone and among others; a full disk, a killed or damaged hmmsearch; on 7,000 sequences with pieces lost, moved, doubled and joined, every region that ITSx's table says it writes is in its file, and no other | passed |
| Stopped and refused (there) | Ctrl+C, `kill`, a closed terminal, the window's stop and `kill -9` at every stage, a program killed under it, three analyses at once; damaged, shifted, old, foreign and changed files, a changed reference or program, too little memory and disk | passed |
| The reference (there) | every name and every letter of the whole of SILVA 144, and every sequence that has both primers letter for letter; damaged files refused | passed |
| The names from the cut beside those from the whole genes (there, `whole-genes/`) | the ASVs of the published libraries | passed: never another genus |
| The statistics (`tests/runtime/check_metagenus_statistics.py`) | against numpy, exact fractions, every permutation one by one, and the published values of scikit-bio's tests (vegan) | passed, 9 checks |
| The window (`tests/packaging/check_metagenus_window.py`) | through its own `wsl.exe`: a reference prepared and cut, the bees added, checked, analysed (the same bytes), stopped, closed in the middle, opened again; a file of the results held by another program | passed, 24 checks |
| In the release folders | the launchers of a Windows folder; the archive for Linux installed, refused, repaired and updated; there, on Linux itself, 96 of the checks above and the window | passed |
| The release's own rehearsals | the Windows installer, the update of an installed version, which brings the two programs, and the window on the updated system; a disk carried to another PC with its references (`update_rehearsal.sh`, `attach_rehearsal.sh`) | passed |
| Unit tests | every known form of headers, the sums of the tables, the settings, what ITSx's answers may be, the texts in ten languages, the window without Linux | pass |
| Against the field's route | the same samples through nf-core/ampliseq or QIIME 2, once | **not done. This is the check that tells whether route A costs anything** |
| Another pair of eyes | a review by somebody who did not write it | not done |
| Reads of a study of our own | the core bee taxa of review §6.1; the share of chloroplasts and mitochondria (review §6.3); real negative controls | not done: there are none yet |

---

## 10 · What to settle before the reads are made

1. **Which primers?** The whole analysis depends on them (review §1), and they cannot be guessed from the
   files — they are in the library-preparation protocol or the sequencing provider's report.
2. **Will negative controls be sequenced?** Without them what came from the reagents cannot be told from what was in the samples
   (review §5), and a reviewer will ask.
