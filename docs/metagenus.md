# MetaGenus: bacteria, fungi and other eukaryotes by a marker gene

MetaGenus takes the reads of an **amplicon** library, in which one piece of one gene was copied: of the **16S** gene (bacteria and
archaea), of the **ITS** region (fungi) or of the **18S** gene (other eukaryotes). It tells the real sequences from sequencing errors,
names the organisms, and leaves tables and a report. It is a window of its own beside MetaPool, in the same folder, and uses the same
Linux system. This page says how to use it; how it works and why is in [amplicon_design.md](amplicon_design.md), and what the
literature says about the choices in [amplicon_review.md](amplicon_review.md).

![The MetaGenus window; the samples and numbers are made up](pictures/metagenus.png)

## Is it the right program?

Whoever made the library names the gene, the region (V3–V4, ITS2…) or the *primers* it was copied with (341F/805R…).

| Your reads | Program | Its db |
|---|---|---|
| **16S amplicon**: bacteria and archaea | **MetaGenus**, «Bacteria, 16S» | SILVA; also GTDB, Greengenes2 |
| **ITS amplicon**: fungi, by ITS1, ITS2 or both | **MetaGenus**, «Fungi, ITS» | UNITE |
| **18S amplicon**: algae, protists, animals and the rest of the eukaryotes | **MetaGenus**, «Eukaryotes, 18S» | PR2 |
| **Shotgun**: all the DNA of the sample was cut up and sequenced, that of viruses too | **MetaPool** | proteins in parts, such as nr_euk ([where to get one](../README.md#the-database)) |

Shotgun and amplicon reads do not mix: shotgun reads do not begin with primers, and MetaGenus says so. Nor can one db serve for another:
that of MetaPool holds proteins, and each of the three genes has a db of its own ([below](#the-reference-the-db-of-metagenus)). One analysis is
of one pair of primers. When every sample holds the copies of two pairs (ITS1 and ITS2 mixed, say), analyse the same files twice, once with each:
only the reads that begin with the chosen primers take part, and the check says what the others begin with.

The pairs of primers it knows; for any other type in both sequences and the lengths between them («Primers of your own»):

| Gene | Region | Primers |
|---|---|---|
| 16S | V3–V4 | 341F/805R |
| | V4 | 515F/806R, today's and that of 2011 |
| | V1–V2, V4–V5, V5–V7 | 27F/338R, 515F/926R, 799F/1193R |
| ITS | ITS1 | ITS1F/ITS2, ITS5/ITS2, ITS1/ITS2, BITS/B58S3 |
| | ITS2 | ITS3/ITS4, gITS7/ITS4, fITS7/ITS4, ITS86F/ITS4, 5.8S-Fun/ITS4-Fun, ITS3-KYO2/ITS4-KYO3 |
| | whole ITS | ITS1F/ITS4 |
| 18S | V4 | TAReuk454FWD1/TAReukREV3, 528F/706R |
| | V9 | 1391F/EukBr, 1389F/1510R |
| | V8–V9 | V8f/1510r |

## What you need

- The reads: FASTQ (`.fastq`, `.fq`, also `.gz`), two files for a sample (R1 and R2) or one.
- **Which primers were used.** It is in the protocol, or ask whoever made the reads. The files do not say it, but MetaGenus sees
  when a pair does not fit.
- A reference: the db the sequences are compared with, one file of 40 to 300 MB, free. You download it yourself and
  MetaGenus prepares it once ([below](#the-reference-the-db-of-metagenus)).
- About 1.2 GB of free memory with a reference that is cut for the primers, about 5 GB with the whole genes of SILVA. The check before an
  analysis says what the chosen one needs.
- MetaPool installed as usual: MetaGenus comes with it.

**Take negative controls with you**: a sample of clean water that goes through the extraction and the copying like the others. Without
it, what comes from the reagents cannot be told from what is in the samples.

## The reference: the db of MetaGenus

MetaGenus compares marker genes, so its db is a file of such genes, each with the names of the organism it is from. It is not the db of
MetaPool or Kaiju, which holds proteins: neither serves in place of the other.

**Nothing is downloaded by itself.** You take the file from the site of the db, and MetaGenus prepares it once: it reads the names,
keeps of every gene the piece between your primers, and tries the result. All analyses then use it. It is kept with MetaPool's
databases on the Linux side and moves with them to a new version.

| Gene | The db | What to download | Then |
|---|---|---|---|
| 16S | **SILVA**, from [ftp.arb-silva.de](https://ftp.arb-silva.de/current/Exports/) | `SILVA_144_SSURef_NR99_tax_silva_trunc.fasta.gz`, 324 MB | Choose the file. Its version, licence and citation are known. *Tried on the whole real file.* |
| ITS | **UNITE**, from [unite.ut.ee](https://unite.ut.ee/repository.php) | The newest release for UTAX and SINTAX **with all eukaryotes**: `utax_reference_dataset_all_20.11.2026.fasta.gz`, 39 MB | Choose the file; the rest is known. It is not cut for primers: whole sequences are compared. *Tried on the whole real file.* |
| 18S | **PR2**, from [its releases](https://github.com/pr2database/pr2database/releases) | `pr2_version_5.1.1_SSU_taxo_long.fasta.gz`, 60 MB | Choose the file; the rest is known. *Tried on the whole real file.* |
| 16S | **GTDB**, from [data.gtdb.ecogenomic.org](https://data.gtdb.ecogenomic.org/releases/latest/genomic_files_all/) | `ssu_all.fna.gz`, 76 MB | Choose the file; fill in the name, version, source, licence and paper. *Tried only on headers written like its own.* |
| 16S | **Greengenes2**, from [ftp.microbio.me](https://ftp.microbio.me/greengenes_release/current/) | `2024.09.backbone.full-length.fna.qza`, 63 MB, and its names, `2024.09.backbone.tax.qza`, 4.5 MB | A `.qza` is a ZIP archive: take the FASTA out of the first and the table of names out of the second, choose both, and fill in the rest. *Tried only on headers and a table written like its own.* |

(The files and sizes as they were in December 2026.)

- **For bacteria take SILVA** unless you want to compare with work that used another one: names differ between them, so results named
  from two different references should not be put side by side.
- **Of UNITE take the file with all eukaryotes, not the one of fungi alone.** The primers copy the ITS of plants too; compared with fungi
  alone, a plant gets the name of a fungus, and with full support. With all eukaryotes it is known for a plant and leaves the table.
  Some 17,000 of its sequences are called «Fungi» and nothing more, or not even that. MetaGenus leaves these out and says how many: they name nothing, and near them a
  well known fungus loses its name too.
- **PR2 has ranks of its own**: domain, supergroup, division, subdivision, class, order, family, genus. The tables call them as PR2 does. Of its files
  take `taxo_long`: in the one for UTAX two of its ranks are joined into one, and MetaGenus refuses it.

1. In the window choose the gene, press «Prepare reference…», then the button that opens the site of its db, and download the file.
2. Choose it at «File of the database (FASTA)». The lines below fill in by themselves for SILVA, UNITE and PR2; for another db fill them in.
3. At «Cut it for the primers» tick the regions you work with (V3–V4, V4…) and press «Prepare». It takes a minute or two. There is
   nothing to tick for the ITS.

A region you need later: «Cut it for them» in the window. Any other db will do whose headers list the ranks between semicolons: MetaGenus asks
which field is which, and which gene it is. When it cannot read a header it says so and prepares nothing; it never guesses.

## In the window

Open `MetaGenus.exe` (on Linux itself `./MetaGenus`), or press «MetaGenus» at the left of MetaPool's window.

1. **Gene, primers and reference.** Choose whom you look for (bacteria, fungi, eukaryotes), the primers, then the reference. The first
   time there is none: «Prepare reference…» (above). When the chosen one was not cut for these primers: «Cut it for them».
2. **Samples.** «Add files…» or «From folder…» finds the pairs by their names; «From table…» reads a table (below). Choose rows
   and give them a *group* (what you compare: healthy and sick, spring and autumn), a *run* when they were sequenced at different times, and tick
   «Negative control» for the controls. Two samples may not have the same name.
3. **Settings.** Usually nothing has to be changed. Two boxes depend on who made the reads: the primers may have been cut off already, or a part
   of the reads may run the other way; when one of them is needed, the check says so.
4. **«Check the reads»** looks at the beginning of every file and changes nothing. It says when a file is damaged, the primers are others, or
   the two reads of a pair are too short to meet. «Start analysis» does the same first.
5. **«Start analysis».** Eight samples of 45,000 pairs take less than a minute on a laptop; thirty of the ITS with 1.4 million pairs together took one
   minute (ITS1) and one and a half (ITS2). «Stop» leaves nothing behind. The result appears in the section «Results»: «Open report».

### What is different for fungi (ITS)

- **The ends of the reads are cut off.** The primers stand in the genes beside the ITS region, and a piece of these genes is in every read. It
  is nearly the same in all fungi, so it would make different fungi look alike. ITSx, the program of the field for this, finds the region itself, and
  only that is compared. A read in which it finds none leaves the analysis and is counted. BITS/B58S3 stand at the ends of the region, so there is nothing to cut off.
- **The region is long in some fungi and short in others.** The two reads of a pair must meet, so fungi with a longer region than both
  reads can span are lost, however many of them there are. **Baker's yeast is a long one**: 438 letters between ITS1F and ITS2, 379 between ITS3 and ITS4. The check
  says from which length on pairs are lost, and the report names the samples in which a quarter of the pairs or more could not be merged. Reads of 2×300 lose fewer than
  2×250, and reads of 2×200 lose the yeast.
- **Species have names**, unlike with the other two genes, but only where the support is enough *and* the sequence is at least 98.5 % the same as one of
  that species in UNITE. Such a name is a good guess and no proof. Near species may have one and the same ITS, and UNITE itself gives one name to a whole group of sequences that lie
  close together; now and then a sequence there has a wrong name. In `taxonomy.tsv` stand the nearest sequence, how much of it is the same, and how many species are as near (`species_as_near`):
  look there before you write a species into a paper.
- **What to expect.** Of two published mixtures of 19 known fungi MetaGenus found all 19 by the ITS1 with ITS1F/ITS2 and reads of 2×250; with another pair and shorter reads 16, and by the ITS2
  16. What was not found was too long for the reads, or hardly copied by the primers. Of the reads 89 to 100 % had a name down to the family, 75 to 93 % down to the genus, 14 to 26 % down to the
  species. **Shares of reads are not shares of fungi**: in the mixtures made to be even *Alternaria* had 14 to 28 % of the reads, and baker's yeast hardly any where it was found at all.

### What is different for other eukaryotes (18S)

**The primers choose who is found.** In published mixtures of 12 algae all 12 were found with V8f/1510r, and 10 with TAReuk454FWD1 and the shorter form of TAReukREV3: these do not fit the two haptophytes
(*Prymnesium*, *Isochrysis*), as the paper about the mixtures says too. In the even one of them an alga had 1 % of the reads and another 13.

**The host is a eukaryote too.** In the gut of an animal or the leaf of a plant most reads may be its own. Write its group into the setting «leave
out the ASVs with one of these names», for example `Metazoa` for all animals: such reads leave the table and are counted in «Where the reads went».
A name of any rank will do, several with commas between them; when no ASV has it, the report says so. The setting is there for the other two genes as well.

## Reading the report

`report.html` is one page and needs no internet.

- **Where the reads went** — look here first. Of the published 16S libraries MetaGenus was checked on, 58 to 87 % of the pairs were kept. When most are lost at
  one step, that step tells why: without the primers — other primers, or they were cut off; not merged — the reads are too short or too poor at
  their ends; no ITS region — other primers than was said, or reads of something else; chimeras — too many cycles of copying.
- **Bacteria (fungi, eukaryotes) in the samples** — the shares of phyla, families, genera and so on in every sample. They are shares of reads, not of cells.
- **How diverse each sample is** — the number of ASVs, Shannon, Simpson and evenness, counted at the same number of reads for all samples, so that a sample
  sequenced deeper does not look richer.
- **How alike the samples are** — a map: samples that lie near each other have similar organisms. With groups there is a test (PERMANOVA). With few
  samples in a group p cannot be small, whatever the samples are: the page says below which p this test cannot go.
- **Negative controls** — what was found in them. A setting («leave out ASVs found more often in negative controls than in samples») takes such ASVs
  out; read this table before you use it.
- **The ASVs** — every sequence with its name and how sure it is.

An **ASV** is a real sequence without its reading errors. It is not a species: one organism may have several, and several may share one. Names go
down to the **genus**, for a piece of the 16S or the 18S seldom tells species apart; only for fungi do they go down to the species (above).

## The files

Every analysis is a new folder `MetaGenus-results/<name>_<date-time>/`. `README.txt` in it says what each file is. For a paper: `reads.tsv` (reads
after every step), `asv_table.tsv`, `taxonomy.tsv`, `asv.fasta`, `taxa/`, `alpha.tsv`, `beta/`; `run.json` holds the versions and settings for the
methods section, and the report lists what to cite. `commands.sh` runs the same steps by hand, without MetaGenus.

Publish the raw reads too (NCBI SRA or ENA): journals ask for them.

## The table of samples

A text file with a line of titles, from Excel as «CSV UTF-8» or from any editor. The last three columns may be missing.

| sample | reads1 | reads2 | group | run | control |
|---|---|---|---|---|---|
| Hive 1 | hive1_R1.fastq.gz | hive1_R2.fastq.gz | healthy | June | |
| Hive 2 | hive2_R1.fastq.gz | hive2_R2.fastq.gz | sick | June | |
| Water | water_R1.fastq.gz | water_R2.fastq.gz | | June | yes |

Names without a folder are looked for beside the table. Every analysis leaves its own `samples.tsv`, which can be used again.

## On the command line

On Windows `.\tools\MetaGenus-cli.cmd …` in the MetaPool folder; on Linux itself `tools/metagenus …`; inside MetaPool's WSL system `scripts/metagenus …`.

```powershell
.\tools\MetaGenus-cli.cmd primers                 # the pairs it knows
.\tools\MetaGenus-cli.cmd prepare-reference --fasta C:\db\SILVA_144_SSURef_NR99_tax_silva_trunc.fasta.gz --pair V3-V4
.\tools\MetaGenus-cli.cmd references              # what is prepared
.\tools\MetaGenus-cli.cmd check --samples C:\reads\samples.tsv --reference silva-144 --pair V3-V4
.\tools\MetaGenus-cli.cmd run --samples C:\reads\samples.tsv --reference silva-144 --pair V3-V4 --out C:\results --name hives
```

The primers say which gene the reads are of, and the reference must be of the same. Fungi, and eukaryotes without the animals:

```powershell
.\tools\MetaGenus-cli.cmd prepare-reference --fasta C:\db\utax_reference_dataset_all_20.11.2026.fasta.gz
.\tools\MetaGenus-cli.cmd run --samples C:\reads\fungi.tsv --reference unite-all-2026-11-20 --pair ITS3-ITS4 --out C:\results
.\tools\MetaGenus-cli.cmd prepare-reference --fasta C:\db\pr2_version_5.1.1_SSU_taxo_long.fasta.gz --pair 18S-V4
.\tools\MetaGenus-cli.cmd run --samples C:\reads\protists.tsv --reference pr2-5.1.1 --pair 18S-V4 --leave-out Metazoa --out C:\results
```

`run --help` lists every setting. For a reference other than SILVA, UNITE and PR2 `prepare-reference` also asks for `--id`, `--name`, `--version`, `--source`,
`--licence` and `--citation`, `--table` when its names are in a file of their own, and `--gene` when its names do not say which it is. Primers of your own:
`--pair custom --forward … --reverse … --shortest … --longest …` (letters between the primers); for the ITS also `--region ITS1`, `ITS2` or `ITS` (the whole), and
`--at-the-ends` when they stand at the ends of the region. A reference is cut for them with `cut-reference --reference ID` and the same options. A cut serves the
primers and the lengths it was made for; for any others the whole genes are compared, which takes more memory and time, and the check says so.
Exit status: 0 done, 1 failed, 2 refused, 130 stopped.

## When it refuses

It says why, in words, and leaves nothing half done. The usual reasons:

| What it says | What to do |
|---|---|
| the reads begin with other primers | choose the pair it names |
| most reads do not begin with the primers | they may have been cut off already: say so in the settings. Or these are no amplicon reads |
| a part of the reads runs the other way | allow both directions in the settings |
| there are letters before the primers | the library has a barcode or a spacer there: ask for the reads without them |
| the two reads of a pair are too short to meet | the region is longer than both reads together: take away a cut to a length, if you set one |
| a part of the reads begins with other primers | the library holds two markers: analyse the same files once more with that pair |
| the primers copy another gene than the reference is of | choose or prepare a reference of the same gene |
| ITSx found no ITS region | other primers than was said, or reads of something else |
| this Linux has no perl | only on Linux itself: install perl, ITSx needs it |
| a file is damaged or was cut short | copy or download it again |
| the two files do not hold the same reads | one of them was filtered, or belongs to another sample: take the files as they came |

## What it does not do

No test which organism differs between groups; no correction for the number of copies of the gene; no tree, and so no UniFrac; no use of the first read alone where
the two reads of a pair do not meet; no long reads (PacBio, Nanopore). The [design](amplicon_design.md) says why, and what is planned.
