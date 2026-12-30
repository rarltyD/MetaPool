# MetaGenus: bacteria by their 16S gene

MetaGenus takes the reads of a **16S amplicon** library, tells the real sequences from sequencing errors, names the bacteria
and archaea, and leaves tables and a report. It is a window of its own beside MetaPool, in the same folder, and uses the same
Linux system. This page says how to use it; how it works and why is in [amplicon_design.md](amplicon_design.md), and what the
literature says about the choices in [amplicon_review.md](amplicon_review.md).

![The MetaGenus window; the samples and numbers are made up](pictures/metagenus.png)

## Is it the right program?

| Your reads | Program | Its db |
|---|---|---|
| **16S amplicon**: one piece of one gene of bacteria and archaea was copied with a pair of *primers* and then sequenced. Whoever made the library names the region (V3–V4, V4…) or the primers (341F/805R…) | **MetaGenus** | SILVA; also GTDB, Greengenes2 ([below](#the-reference-the-db-of-metagenus)) |
| **Shotgun**: all the DNA of the sample was cut up and sequenced, that of fungi and viruses too | **MetaPool** | proteins in parts, such as nr_euk ([where to get one](../README.md#the-database)) |
| **ITS amplicon**: fungi | not yet | [UNITE](https://unite.ut.ee/repository.php), now 10.2 (20 November 2026) |
| **18S amplicon**: other eukaryotes | not yet | [PR2](https://pr2-database.org/) |

Shotgun and amplicon reads do not mix: shotgun reads do not begin with primers, and MetaGenus says so. ITS is not one more region of 16S: its
length differs from one fungus to the next, so the two reads of a pair do not always meet, and that needs steps of its own. Until they are there,
UNITE with primers of your own is no way around it: MetaGenus keeps only Bacteria and Archaea. Nor is MetaPool: it compares proteins, and ITS
codes for none.

## What you need

- The reads: FASTQ (`.fastq`, `.fq`, also `.gz`), two files for a sample (R1 and R2) or one.
- **Which primers were used.** It is in the protocol, or ask whoever made the reads. The files do not say it, but MetaGenus sees
  when a pair does not fit.
- A reference: the db the sequences are compared with, usually SILVA, one file of about 300 MB, free. You download it yourself and
  MetaGenus prepares it once ([below](#the-reference-the-db-of-metagenus)).
- About 1.2 GB of free memory with a reference that is cut for the primers, about 5 GB with the whole genes.
- MetaPool installed as usual: MetaGenus comes with it.

**Take negative controls with you**: a sample of clean water that goes through the extraction and the copying like the others. Without
it, bacteria from the reagents cannot be told from those of the samples.

## The reference: the db of MetaGenus

MetaGenus compares 16S genes, so its db is a file of such genes, each with the names of the organism it is from. It is not the db of
MetaPool or Kaiju, which holds proteins: neither serves in place of the other.

**Nothing is downloaded by itself.** You take the file from the site of the db, and MetaGenus prepares it once: it reads the names,
keeps of every gene the piece between your primers, and tries the result. All analyses then use it. It is kept with MetaPool's
databases on the Linux side and moves with them to a new version.

| The db | What to download | Then |
|---|---|---|
| **SILVA**, from [ftp.arb-silva.de](https://ftp.arb-silva.de/current/Exports/) | `SILVA_144_SSURef_NR99_tax_silva_trunc.fasta.gz`, 324 MB | Choose the file. Its version, licence and citation are known. *Tried on the whole real file.* |
| **GTDB**, from [data.gtdb.ecogenomic.org](https://data.gtdb.ecogenomic.org/releases/latest/genomic_files_all/) | `ssu_all.fna.gz`, 76 MB: bacteria and archaea | Choose the file; fill in the name, version, source, licence and paper. *Tried only on headers written like its own.* |
| **Greengenes2**, from [ftp.microbio.me](https://ftp.microbio.me/greengenes_release/current/) | `2024.09.backbone.full-length.fna.qza`, 63 MB, and its names, `2024.09.backbone.tax.qza`, 4.5 MB | A `.qza` is a ZIP archive: take the FASTA out of the first and the table of names out of the second, choose both, and fill in the rest. *Tried only on headers and a table written like its own.* |

(The files and sizes as they were in December 2026.) **Take SILVA** unless you want to compare with work that used another one: names
differ between them, so results named from two different references should not be put side by side.

1. In the window press «Prepare reference…», then «Open SILVA's site», and download the file.
2. Choose it at «File of the database (FASTA)». The lines below fill in by themselves for SILVA; for another db fill them in.
3. At «Cut it for the primers» tick the regions you work with (V3–V4, V4…) and press «Prepare». It takes a minute or two.

A region you need later: «Cut it for them» in the window. Any other db will do whose headers list the ranks between semicolons: MetaGenus asks
which field is which. When it cannot read a header it says so and prepares nothing; it never guesses.

## In the window

Open `MetaGenus.exe` (on Linux itself `./MetaGenus`), or press «MetaGenus» at the left of MetaPool's window.

1. **Primers and reference.** Choose the primers, then the reference. The first time there is none: «Prepare reference…» (above). When the
   chosen one was not cut for these primers: «Cut it for them».
2. **Samples.** «Add files…» or «From folder…» finds the pairs by their names; «From table…» reads a table (below). Choose rows
   and give them a *group* (what you compare: healthy and sick, spring and autumn), a *run* when they were sequenced at different times, and tick
   «Negative control» for the controls. Two samples may not have the same name.
3. **Settings.** Usually nothing has to be changed. Two boxes depend on who made the reads: the primers may have been cut off already, or a part
   of the reads may run the other way; when one of them is needed, the check says so.
4. **«Check the reads»** looks at the beginning of every file and changes nothing. It says when a file is damaged, the primers are others, or
   the two reads of a pair are too short to meet. «Start analysis» does the same first.
5. **«Start analysis».** Eight samples of 45,000 pairs take less than a minute on a laptop. «Stop» leaves nothing behind. The result appears in the
   section «Results»: «Open report».

## Reading the report

`report.html` is one page and needs no internet.

- **Where the reads went** — look here first. Of the published libraries MetaGenus was checked on, 58 to 87 % of the pairs were kept. When most are lost at
  one step, that step tells why: without the primers — other primers, or they were cut off; not merged — the reads are too short or too poor at
  their ends; chimeras — too many cycles of copying.
- **Bacteria in the samples** — the shares of phyla, families or genera in every sample. They are shares of reads, not of cells.
- **How diverse each sample is** — the number of ASVs, Shannon, Simpson and evenness, counted at the same number of reads for all samples, so that a sample
  sequenced deeper does not look richer.
- **How alike the samples are** — a map: samples that lie near each other have similar bacteria. With groups there is a test (PERMANOVA). With few
  samples in a group p cannot be small, whatever the samples are: the page says below which p this test cannot go.
- **Negative controls** — what was found in them. A setting («leave out ASVs found more often in negative controls than in samples») takes such ASVs
  out; read this table before you use it.
- **The ASVs** — every sequence with its name and how sure it is.

An **ASV** is a real sequence without its reading errors. It is not a species: one bacterium may have several, and several may share one. Names go
down to the **genus**; this piece of the gene seldom tells species apart.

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

`run --help` lists every setting. For a reference other than SILVA `prepare-reference` also asks for `--id`, `--name`, `--version`, `--source`,
`--licence` and `--citation`, and `--table` when its names are in a file of their own. Primers of your own: `--pair custom --forward … --reverse … --shortest … --longest …` (letters between the primers).
A reference is cut for them with `cut-reference --reference ID` and the same five. A cut serves the primers and the lengths it was made for; for any others the
whole genes are compared, which takes more memory and time, and the check says so.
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
| a file is damaged or was cut short | copy or download it again |
| the two files do not hold the same reads | one of them was filtered, or belongs to another sample: take the files as they came |

## What it does not do

No test which bacterium differs between groups; no correction for the number of copies of the gene; no tree, and so no UniFrac; no long reads (PacBio, Nanopore).
The [design](amplicon_design.md) says why, and what is planned.
