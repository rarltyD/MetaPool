# Changelog

What changed in each version, for someone who uses MetaPool.

## 1.1 — 1 January 2027

New:

- **MetaGenus names fungi and other eukaryotes too**, not only bacteria: the ITS region of fungi with the db UNITE, the 18S gene of eukaryotes with
  PR2. Choose whom you look for, then the primers; 22 pairs are known, and your own can be typed. ITSx cuts the genes beside the ITS off the reads.
  A fungus is named down to the species when its sequence is nearly the same as one of that species.
- MetaGenus says before an analysis from which length on the two reads of a pair cannot meet, and leaves out the sequences of the names you give it,
  the host's own for example.
- **Trimming.** «Trim…» on the samples' page, and `metapool trim` on the command line, cut adapters, poor tails and runs of G off the reads with fastp and
  leave out the reads that are too short or too poor then. The new files go to a folder of their own with a report; yours are only read. Trim
  before MetaCleaner: it does not recognise a host's read with an adapter at its end ([when it is worth it](docs/trimming.md#when-it-is-worth-it)).

Corrected:

- One file given twice under two names, a hard link, was counted as two by `metapool run` and `metacleaner clean`. It is refused now.
- `metacleaner clean -1 S1_L001_R1_001.fastq.gz …` named the sample `S1_L001_R1_001`; now `S1_L001`, as «From folder…» does.
- MetaCleaner failed on very long names of samples (more than about 120 letters that are not Latin), and gave a sample named «con» or «aux» files
  that Windows 10 may not open.
- In the `asv.fasta` of MetaGenus repeats of one letter stood in small letters. All letters are capital now.
- «Stop the job and close MetaPool?»: when the job ended while the question was open, «Yes» closed nothing.
- MetaCleaner's window, closed in the middle of its work, left the list of samples in the folder `work`.
- On Linux the other windows could be used while a dialog was open.
- The scripts that build the packages of Bowtie2, VSEARCH and cutadapt did not start from an unpacked archive: two files they need were missing there.

The search is the same as in 1.0. An update takes the databases along, and the references of MetaGenus that 1.0 prepared serve as they are.

## 1.0 — 29 December 2026

The first release.

- **Kaiju over a database in parts.** A protein database too large for the memory of one PC is searched part by part, and every read gets the
  answer of whole-index Kaiju 1.10.3: the same status, the same taxon, the same length or score. MEM and Greedy; Greedy by levels when the
  parts do not fit in memory together.
- **A window in ten languages and a command line**, on Windows 10 and 11 (with WSL 2) and on Linux itself.
- **Long analyses.** Stop and resume; batches of samples, also in turns that fit the disk; limits of memory, threads and disk that refuse a
  job in words and never drop a read.
- **Results.** Kaiju's own output files, Krona charts, tables for every rank, a report for a browser, and the comparison of samples with each
  other and with negative controls.
- **Databases.** nr_euk from NCBI's BLAST volumes, RefSeq viral, your own protein FASTA, or a ready Kaiju index.
- **MetaCleaner** removes the reads of a host with Bowtie2 before the analysis.
- **MetaGenus** names the bacteria in 16S amplicon reads with cutadapt, VSEARCH and a reference of your choice (SILVA, GTDB or Greengenes2).
  Every command it ran stands in its results and gives the same files by hand.

How it was checked: [the README](README.md#what-has-been-checked) and [the comparison with Kaiju](docs/equivalence_report.md).
