# The viruses database (NCBI RefSeq viral) for MetaPool

`scripts/build_viruses.py` (started by **`tools\Build-viruses.cmd`** in the MetaPool folder) builds Kaiju's
«viruses» database: the proteins of every NCBI RefSeq viral genome. The database is small — a laptop with 8
GB of memory builds it.

| RefSeq, release 237 (September 2026) | |
|---|---:|
| Genomes | 19,621 |
| Proteins | 717,708 |
| Amino acids | 173.4 million |
| Download | 0.46 GB + taxonomy 0.08 GB |
| The finished database | 1.06 GB, **1 part** (index 0.26 GB) |
| Build after the download | ~5 minutes |

One part means an analysis on it runs as plain monolithic Kaiju.

## Starting it

Double-click `tools\Build-viruses.cmd`. At the end: `Done: …/databases/viruses_refseq_237 (1 part(s), 1.06 GB)`. The
database appears in the MetaPool window → «Database & runtime». The folder `~/viruses_build` in Linux can be
deleted afterwards.

If it broke off or the PC switched off — run it again: the download continues from the same byte. A second
builder started meanwhile is refused (also one with another `--work` folder that would make the same
database).

## What exactly is in the database

The same as `kaiju-makedb -s viruses` of Kaiju 1.10.3 gives:

- the files `refseq/release/viral/viral.N.genomic.gbff.gz`;
- every `/translation` is a protein named `protein_id_taxid`; `B`/`Z` become `D`/`E`, only the 20 amino
  acids stay (the rules of `kaiju-gbk2faa.pl`);
- taxon numbers are renamed by `merged.dmp`.

Differences that do not affect the search: a protein is written on one line; proteins with no letters left
are not written (release 237 has none).

One RefSeq release: the release number and the files' MD5 are read at the very start from NCBI's catalogue
(`release<N>.files.installed`); a file of another release is not taken.

## Verified (the whole release 237)

- **Proteins:** the unchanged `kaiju-gbk2faa.pl` and the Perl line of `kaiju-makedb` on the same file gave
  the same 717,708 proteins — byte for byte (699,195 proteins of the original Perl output span several
  lines; compared after joining the lines).
- **Index:** plain Kaiju on the index built by the `kaiju-makedb` commands
  (`kaiju-mkbwt -e 3 -a ACDEFGHIKLMNPQRSTVWY`) and on the MetaPool index — the same output: MEM and Greedy,
  single-end and paired reads, 0 differences.
- **MetaPool jobs** (the whole database and the same database in 3 parts; MEM and Greedy; single-end and
  paired) against plain Kaiju on the `kaiju-makedb` index: 8 jobs, 0 differences (status, taxid,
  score/length of every read).
- **The disk-saving build = the ordinary builder** on real data: 23 files (3 indexes and the packed
  proteins) byte for byte.
- Reads: 4,200 single and 2,100 pairs of 150 bp, cut from the viral genomes themselves (19,621 genomes),
  half with 2 % substitutions, 5 % random DNA.

**Not verified:** a build on another PC; RefSeq releases with several `viral.N` files (there is one now);
real metagenomic samples on this database.
