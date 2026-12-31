<p align="center"><img src="docs/pictures/logo.png" width="104" alt=""></p>
<h1 align="center">MetaPool</h1>
<p align="center"><b>Kaiju over a database split into parts — with exactly the answer whole-index Kaiju gives.</b></p>
<p align="center">
  <a href="https://github.com/rarltyD/MetaPool/actions/workflows/unit-tests.yml"><img src="https://github.com/rarltyD/MetaPool/actions/workflows/unit-tests.yml/badge.svg" alt="unit tests"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0--or--later-2f7a4b" alt="GPL-3.0-or-later"></a>
  <img src="https://img.shields.io/badge/Kaiju-1.10.3-2a5d9f" alt="Kaiju 1.10.3">
  <img src="https://img.shields.io/badge/Windows%2010%2F11-WSL%202-6a655c" alt="Windows 10/11 with WSL 2">
  <img src="https://img.shields.io/badge/Linux-x86__64-6a655c" alt="Linux x86_64">
</p>
<p align="center">
  <a href="#install">Install</a> ·
  <a href="#the-database">The database</a> ·
  <a href="#mem-and-greedy-over-parts">MEM and Greedy</a> ·
  <a href="#built-on-kaiju">Built on Kaiju</a> ·
  <a href="#metacleaner-and-metagenus">MetaCleaner and MetaGenus</a> ·
  <a href="#what-has-been-checked">What has been checked</a>
</p>

MetaPool classifies metagenomic reads with [Kaiju](https://github.com/bioinformatics-centre/kaiju) when the protein
database is too large for one index in memory: a whole index of NCBI nr_euk needs about 200–500 GB of RAM. MetaPool builds the
database in **parts** that fit your computer, searches every read in **every** part, and puts the answers together so that each
read gets the same status, taxon and length or score as from Kaiju on the whole index.

It has a window in ten languages and a command line, and runs on Windows and on Linux. On Windows the search works in a Linux
system of its own under WSL 2.

> **Status: version 1.1.** [Checked read by read](#what-has-been-checked) against plain Kaiju: MEM and Greedy on small and medium
> databases and on RefSeq viral, MEM also on nr_euk 2023 with 1.6 million reads. No difference was found.

![The MetaPool window: two samples, the viruses database, Greedy](docs/pictures/new_analysis.png)

## Install

**You need** a 64-bit PC with Windows 10/11 or Linux, and memory for one part of the database: 16 GB of RAM for small ones
(viruses), 64 GB for nr_euk 2023, 256 GB for nr_euk 2026. No GPU ([requirements](docs/requirements.md)).

Take the archive for your system from [Releases](https://github.com/rarltyD/MetaPool/releases). Kaiju and everything else is inside,
so the installation needs no internet.

**On Windows** (`MetaPool-1.1.zip`, ~465 MB):

1. WSL 2 has to be there. If it is not: open PowerShell as administrator, run `wsl --install --no-distribution`, restart the PC.
2. Unpack the ZIP into a folder with a short path, for example `E:\MetaPool-1.1`.
3. In that folder run the installer. The folder you give it will hold all databases, so take a large drive, not `C:`. It takes
   about 5 minutes.

   ```powershell
   .\Install-MetaPool.cmd --location E:\MetaPool\wsl
   ```

4. Open `MetaPool.exe`. The program is not signed, so Windows may warn at the first start: «More info» → «Run anyway».

**On Linux** (`MetaPool-1.1-linux-x86_64.tar.gz`, ~80 MB; no administrator rights):

```bash
tar xzf MetaPool-1.1-linux-x86_64.tar.gz && cd MetaPool-1.1-linux
./install.sh --location /data/metapool      # a disk with room for the databases; under a minute
./MetaPool                                  # the window; it needs python3-tk
```

**The first analysis.** In the window: «Database & runtime» → «Install tiny example», an artificial database to try the program
with; reads for it are in the folder `examples/tiny`. Then «New analysis» → samples, database, MEM or Greedy, RAM limit →
«Start analysis». For real samples you need a [real database](#the-database): the viruses are the quickest to get.

The same on the [command line](docs/cli.md), which needs no screen (on Linux the commands begin with `tools/metapool`):

```powershell
.\tools\MetaPool-cli.cmd databases
.\tools\MetaPool-cli.cmd run --db viruses_refseq_237 --mode mem -1 R1.fq.gz -2 R2.fq.gz --ram 16 --out results
.\tools\MetaPool-cli.cmd resume RUN_ID --out results
```

**To update**, unpack the new archive into a new folder and run `.\Install-MetaPool.cmd --update` there (on Linux
`./install.sh --update --location /data/metapool`). The databases move to the new version.

More: [installing on Windows](docs/new_pc_install.md), [on Linux](docs/linux.md) (checked on Ubuntu 24.04 only),
[the window](docs/gui.md).

> [!WARNING]
> Never run `wsl --unregister` on the MetaPool system: it deletes the disk with all databases.

## The database

**MetaPool has a db type of its own, and builds it itself.** A Kaiju db is one index, and the search holds all of it in memory.
A MetaPool db is a folder with the same proteins in **parts**: each part has an index of its own and fits your computer, and all of
them together are searched as one db.

![NCBI's data is first turned into protein FASTA, a Kaiju index gives its proteins back; MetaPool cuts them into parts and makes an index for each](docs/pictures/database.svg)

**Where to get one.** Nothing is downloaded until you start a builder. A build that was stopped goes on from the same place.

| From | How it becomes a MetaPool db | Start |
|---|---|---|
| **NCBI: nr_euk** — bacteria, archaea, viruses, fungi, microbial eukaryotes | The builder downloads nr as BLAST volumes (~380 GB), turns them into protein FASTA with a taxon for each protein, cuts it into parts and indexes them. Several days; ~910 GB of disk at the peak, ~832 GB when ready; 6 parts on a PC with 256 GB of RAM ([more](docs/nr_euk_build.md)) | `tools\Build-nr_euk.cmd` |
| **NCBI: viruses** — RefSeq | The builder downloads the genomes (~0.5 GB) and takes their proteins. ~5 minutes after the download, ~1 GB, one part; a PC with 8 GB of RAM can build it ([more](docs/viruses_build.md)) | `tools\Build-viruses.cmd` |
| **Kaiju: a ready index** from [its download page](https://bioinformatics-centre.github.io/kaiju/downloads.html) | The proteins are read back out of the index and cut into parts, and each part is indexed again. nr_euk 2023: ~78 hours on a PC with 256 GB of RAM, ~335 GB when ready; after that 64 GB are enough to search it ([more](docs/nr_euk_from_fmi.md)) | `scripts/nr_euk_from_fmi.py` |
| **Your own proteins** | A FASTA with headers `>accession_taxid`, and NCBI's `nodes.dmp` ([the form](docs/database_packages.md#building)) | the window: «Database & runtime» → «Build database…» |

On Linux the builders are `tools/build-nr_euk` and `tools/build-viruses`. A ready Kaiju index that fits your memory can also be used
as it is, as a db of one part: `scripts/import_kaiju_index.py`.

**What is in the folder** ([in full](docs/database_packages.md)):

| | |
|---|---|
| `indices/` | an index for each part, made with Kaiju's own `kaiju-mkbwt` and `kaiju-mkfmi` |
| `proteins/` | the proteins of each part, packed three letters into 13 bits: matches from different parts are compared by them |
| `nodes.dmp`, `names.dmp` | the taxonomy the db was built with |
| `database.json` | the sizes of the whole db and of every part, where it came from, and the SHA-256 of every file; an analysis checks them first |

How many parts there are depends on the memory of the computer that will search ([how to choose](docs/database_sizing.md)).

## MEM and Greedy over parts

![Every read is searched in every part; the merge replays Kaiju's decisions once over all parts](docs/pictures/how_it_works.svg)

MetaPool has the two modes of Kaiju, with the same settings and defaults, but both are **modified** to work over parts:

- **MEM** looks for the longest piece of the translated read that a protein has letter for letter. It is the faster one.
- **Greedy** also lets a few letters differ (3 by default) and takes the best score. It is the more sensitive one.

The difference is **where the decision is taken**. Kaiju decides while it searches, with the whole index before it. From one part
nobody can decide: a longer match may lie in another part, and so may the one at which Kaiju stops looking; and the best of the
parts' answers is not always the answer of the whole index ([why](docs/kaiju_and_metapool.md#why-parts-need-more-than-a-merge)). So the modified
Kaiju only **reports** what its part holds, and a program of MetaPool **decides once**, for all parts:

| | Kaiju, on the whole index | MetaPool, over the parts |
|---|---|---|
| **MEM** | finds the longest exact match at every place of the read, keeps the longest of all and names the taxon | Each part gives the length of the longest match at every place of the read, and where its own longest ones are. `mpmem` takes the longest over all parts, stops where Kaiju would stop, keeps as many equal matches as Kaiju keeps, and names the taxon |
| **Greedy** | starts from exact pieces, changes letters one by one, always goes on with the best candidate, and names the taxon of the best score | The parts answer questions: how long is the match that ends here, does this word occur with one letter changed, how far does it go on? `mpgreedy` goes through Kaiju's own steps on the answers of all parts: which candidate is next, what to do with equal scores, when to stop, the E-value for the size of the whole db |
| **In memory** | the whole index | MEM loads each part once, as many at a time as the RAM limit allows. Greedy holds all parts at once if they fit; if not, it goes **by levels**: the exact matches of all reads in every part, then those with one letter changed, then with two, then with three |
| **Result** | status, taxon, length or score | the same |

The modified Kaiju also reads the index of a part in place from its file, without a copy of its own in memory. All changes to Kaiju
are open, in [`patches/kaiju/`](patches/kaiju/README.md); how it works in detail: [MEM](docs/mem_v2_design.md),
[Greedy](docs/greedy_frontier_v3.md), [Greedy by levels](docs/greedy_levels_design.md). A db in one part needs none of this: it is
searched by Kaiju itself, unchanged.

## What it does

- **Fits the PC.** You give a RAM limit; MetaPool searches as many parts at once as fit. A job that cannot fit the
  memory or the disk is refused with what it needs. A limit never drops a read, a match or a candidate.
- **Stops and resumes.** Finished parts are kept after an error, a shutdown or «Stop».
- **Many samples.** A batch of up to 64 samples searched together, or in turns that fit the free disk.
- **Results you know.** Kaiju's own `kaiju.out`, `kaiju2table` tables and Krona, plus rank tables, organism groups, a
  run log and an HTML report.
- **Trims reads.** «Trim…» cuts adapters and poor tails off the reads with [fastp](https://github.com/OpenGene/fastp), into new files
  ([when it is worth it](docs/trimming.md)).
- **Compares samples** with each other or with controls: which taxa are enriched, with a Welch test when there are
  replicates ([why not read subtraction](docs/metacleaner_reads_design.md)).

| Results | Krona |
|---|---|
| ![The Results section with the table of taxa](docs/pictures/results.png) | ![The Krona chart of one sample](docs/pictures/krona.png) |

<sub>The pictures show demonstration samples: synthetic reads against RefSeq viral.</sub>

## Built on Kaiju

The classifier inside MetaPool is [Kaiju](https://github.com/bioinformatics-centre/kaiju) by Peter Menzel and Anders Krogh: how a
read is translated, matched, scored and given a taxon is theirs. MetaPool adds what a db in parts needs, and a window.

| From Kaiju | Added by MetaPool |
|---|---|
| MEM and Greedy, the SEG filter, the E-value, the choice of a taxon | the same over a db in parts, with one decision for all of them |
| the index, and the programs that make it | the builders: from the source to a db whose parts fit the memory |
| `kaiju.out`, `kaiju2table`, the export to Krona | tables by rank, organism groups, comparison of samples, an HTML report |
| the command line | a window, a RAM limit, jobs that stop and resume |

**Which one to take?** When the whole index fits in your computer's memory, Kaiju itself is all you need. It also searches with
proteins (`kaiju -p`), has `kaijux` and `kaijup`, and runs on macOS. MetaPool is for a db that does not fit, and for those who want a
window on Windows or Linux. [Kaiju and MetaPool side by side](docs/kaiju_and_metapool.md).

## MetaCleaner and MetaGenus

Two more programs come in the same archive. They are additions: each has a window and a command line of its own, and MetaPool works
without them.

| MetaCleaner | MetaGenus |
|---|---|
| ![MetaCleaner: a host, three samples and the settings](docs/pictures/metacleaner.png) | ![MetaGenus: the primers, a reference, the samples and their groups](docs/pictures/metagenus.png) |

<sub>The samples and numbers in these two pictures are made up.</sub>

### MetaCleaner: host reads out of a sample

Takes the reads of the host (bee, fish…) out of a metagenome with [Bowtie2](https://github.com/BenLangmead/bowtie2) and writes the
rest as FASTQ, ready for MetaPool. **Its db** is the genome of the host: you give the FASTA of an assembly, for example from NCBI,
and MetaCleaner makes the index from it once ([how it works](docs/metacleaner_design.md)). Trim the reads first: a host's read with an
adapter at its end is not recognised ([why](docs/trimming.md#when-it-is-worth-it)).

*Checked against plain Bowtie2: 850 random cleanings, 973,218 records, 0 differences.*

### MetaGenus: bacteria, fungi and other eukaryotes in amplicon reads

For libraries of one marker, not for shotgun reads: the 16S gene (bacteria and archaea), the ITS region (fungi) or the 18S gene
(eukaryotes in general). From the primers to the tables, the diversity and a report, with cutadapt, VSEARCH and, for the ITS, ITSx
([guide](docs/metagenus.md)).

**Its db is another one**: markers with the names of their owners, not proteins. MetaPool's and Kaiju's databases do not serve here.
MetaGenus does not download it by itself; you take one file, once:

| You look for | The db | The file |
|---|---|---|
| bacteria (16S) | SILVA 144 | `SILVA_144_SSURef_NR99_tax_silva_trunc.fasta.gz`, 324 MB |
| fungi (ITS) | UNITE 10.2 | `utax_reference_dataset_all_20.11.2026.fasta.gz`, 39 MB |
| other eukaryotes (18S) | PR2 5.1.1 | `pr2_version_5.1.1_SSU_taxo_long.fasta.gz`, 60 MB |

1. Choose whom you look for, press «Prepare reference…», then the button that opens the site of the db, and download the file.
2. Choose the file. Its version, licence and citation are filled in.
3. Tick the region your primers copy (V3–V4, V4…; for fungi there is nothing to tick) and press «Prepare»: a minute or two, once for all
   analyses.

Files of GTDB and Greengenes2 are read too ([which files, and how](docs/metagenus.md#the-reference-the-db-of-metagenus)). In shotgun reads
fungi and other eukaryotes are found by MetaPool itself, with nr_euk.

*Checked on published reads: honey-bee guts, and mixtures whose members are known, of bacteria, of 19 fungi and of 12 algae. The files are
the same as its commands give by hand, and the members that were found have the names that the db gives to their letters
([which were found, and which not](docs/amplicon_design.md)).*

## What has been checked

Every change to the search is compared with plain Kaiju 1.10.3 read by read: status, taxon, and length or score.

| Checked | Result |
|---|---|
| Greedy over 2 and 3 parts in every order, several settings, E-value boundaries, a medium database | 10,244 comparisons, 0 differences |
| MEM over parts, 21 pairs of a database and a read set | 0 differences |
| 2,000 real Nanopore reads, 1,792 real MiSeq pairs | 0 differences |
| MEM on nr_euk 2023 in 47 parts, 1.6 million reads (status and taxon) | 0 differences |
| Whole analyses of random small databases, reads and settings: 13,357 jobs, 3.6 million answers | 0 differences |
| Stop and resume, updates, the command line | passed |
| The Linux version, on Ubuntu 24.04: installation, update, MEM and Greedy on a medium database | 0 differences |

How each comparison was made is in [the full report](docs/equivalence_report.md). Like any tests, they do not prove equality for every
database and every read.

**Where the two can differ.** At a few rare sizes of an index, a search over the whole of it and a search over its parts find some
matches at another length or place, so a few reads may get another taxon
([the two cases, and what MetaPool does](docs/kaiju_and_metapool.md#where-the-two-can-differ)).

## Documentation

The [guide to the documents](docs/README.md) lists them all. Start with [installing](docs/new_pc_install.md) ([on Linux](docs/linux.md)),
[the window](docs/gui.md), [the command line](docs/cli.md) or [the architecture](docs/architecture.md). What changed in each
version is in the [changelog](CHANGELOG.md).

| Path | What |
|---|---|
| `src/metapool/` | the application: window, jobs, merging, databases, trimming, MetaCleaner, MetaGenus, command line |
| `native/` | the C++ tools: `mpmem` (MEM), `mpgreedy` (Greedy), `mppack` and `mpfmi` (proteins of a database); `itsx/`: the step of ITSx; `launcher/`: `MetaPool.exe` |
| `patches/kaiju/` | the Kaiju patches used for the search over parts |
| `vendor/` | the pinned Kaiju 1.10.3 source and the pins of the other packages |
| `scripts/` | installers, database builders, release builders |
| `tests/` | the unit tests GitHub runs, and what the checks against real Kaiju cover ([tests/README.md](tests/README.md)) |

## Development

```powershell
$env:PYTHONPATH = "src"; python -B -m unittest discover -s tests/unit   # Python 3.12 with Tk
```

See [CONTRIBUTING.md](CONTRIBUTING.md). The rule of the project: **a check that was not run is never called passed.**

## Support and funding

MetaPool is written by one author, and runs on the hardware one research project could buy: a laptop and a single
256 GB server. The directions below are planned, not promised — each needs hardware or time the project does not have.

- **A GPU version of the search.** Kaiju's search is bound by memory, not by arithmetic, so whether a GPU would help at
  all is an open question. Nobody here can answer it: the project has no GPU to measure on. That is why it is listed
  and not started.
- **Reference databases larger than nr_euk.** Building one costs days of a 256 GB machine and hundreds of gigabytes of
  disk, and the read-by-read comparison with whole-index Kaiju that this project insists on costs as much again.
- **Other people's computers.** MetaPool has run on the author's own machines so far. Reports from others, on other versions of
  Windows and Linux and on large databases, would help most.

If you would like to support the work, fund one of these, or collaborate — as a user, a reviewer or a tester — write to
**kerimov03.t14@gmail.com**. Bugs and questions belong in [issues](https://github.com/rarltyD/MetaPool/issues) instead;
[CONTRIBUTING.md](CONTRIBUTING.md) says what to put in one.

## License and credits

MetaPool — Copyright © 2026 rarltyD, free software under the **GNU General Public License v3 or later**
([LICENSE](LICENSE)). To cite it, use «Cite this repository» ([CITATION.cff](CITATION.cff)), and please cite Kaiju too.

- **Kaiju** — © 2015–2022 Peter Menzel and Anders Krogh, GPLv3 (Menzel, Ng & Krogh, *Nat. Commun.* 7, 11257, 2016). The
  authors kindly agreed to its use in this project. MetaPool's changes to Kaiju are the patches in `patches/kaiju/`
  (rarltyD, 2026), used only for the searches over parts; whole-index runs use unchanged Kaiju.
- **Bowtie2 2.5.5** — Langmead & Salzberg, GPLv3; built from its GitHub source for MetaCleaner.
- **VSEARCH 2.33.0** — Rognes, Flouri, Nichols, Quince & Mahé (*PeerJ* 4, e2584, 2016), GPLv3 or BSD-2; built from its GitHub
  source for MetaGenus.
- **cutadapt 5.2** — Martin (*EMBnet.journal* 17, 10, 2011), MIT; its authors' own packages, for MetaGenus.
- **ITSx 1.1.3** — Bengtsson-Palme et al. (*Methods Ecol. Evol.* 4, 914–919, 2013), GPLv3, with **HMMER 3.4** — Eddy, BSD; for the
  fungi in MetaGenus.
- **fastp 1.4.0** — Chen (*iMeta* 4(5), e70078, 2025), MIT; built from its GitHub source for the trimming.
- **KronaTools 2.8.1** — Ondov, Bergman & Phillippy; its license is in the bundled archive.
- **Ubuntu 24.04 WSL image** — Canonical, from the official Microsoft list (pinned by SHA-256).
- The archives also bring Python and a few libraries. [Every version, its license and where its source is](docs/third_party.md).

**Tools used in development.** AI coding assistants were used as auxiliary programming tools: **Claude Code** (Anthropic)
for code, documentation and the window's machine translations, and **OpenAI Codex**, with read-only access, for reviews
and proposed changes. They are tools, not authors; the design decisions and the project's rules are the author's.
