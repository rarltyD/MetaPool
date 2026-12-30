# Changelog

What changed in each version, for someone who uses MetaPool.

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
