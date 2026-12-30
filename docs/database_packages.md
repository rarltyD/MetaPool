# MetaPool's own type of database

A Kaiju database is one index (`.fmi`) and a taxonomy. MetaPool has a type of its own, a *package*: a folder with the same
proteins in **parts**, an index for each part, the proteins themselves in a packed form, the taxonomy, and a manifest that makes
one database of them all. MetaPool builds it itself, from one of three sources:

- **NCBI.** nr comes as BLAST volumes, the viruses of RefSeq as genomes; both are first turned into a protein FASTA with a taxon for
  each protein.
- **A ready Kaiju index.** Its proteins are read back out of it.
- **A protein FASTA of your own.**

Then the proteins are cut into parts that fit the memory of the computer that will search, and each part gets its index from
Kaiju's own programs.

![From NCBI, a Kaiju index or a FASTA to a MetaPool database](pictures/database.svg)

The builders of nr_euk and of the viruses download what they need when you start them; nothing else in MetaPool downloads
references. A package lies in the Linux runtime (`<runtime>/databases/<id>/`), appears there only when it is complete and is never
changed afterwards: a new version gets a new ID.

## What a package holds

| File | What |
|---|---|
| `database.json` | the manifest: ID, record and residue totals, the parts (records, residues, index file, its SHA-256 and size), the taxonomy and names with their SHA-256, the builder engine (build ID, upstream commit, manifest SHA-256), the provenance (sources, partition rule, builder settings, import receipts) and the packed proteins |
| `indices/<part>.fmi` | one Kaiju index per part, built by the standard `kaiju-mkbwt` and `kaiju-mkfmi` |
| `proteins/` | the packed proteins of every part: residues three per 13 bits (`<part>.r13`), names, offsets, taxa — what MEM v2 and Greedy read |
| `nodes.dmp`, `names.dmp` | the taxonomy, copied and pinned |
| `methods.json` | which analysis methods the database is for («By parts (MetaPool)» or «Whole index (Kaiju)») and which Kaiju build made the indexes (`built_by`); written beside `database.json`, not part of the pinned package |
| `README.txt` | the same for a person who opens the folder; for a database in parts it warns that a single part index must not be given to plain `kaiju` — it would search that part alone and answer differently from the whole database, without an error |
| `commands.jsonl`, `logs/` | every builder command with its argv, time and peak memory, and its logs |

The sum of the parts' records and residues must equal the totals, and each part's numbers must equal the
native header of its `.fmi` (Kaiju 1.10.3, LP64 little-endian); a header is not a full proof of a foreign
index's inner correctness. Every job pins the package by SHA-256 and checks it before use (the first check
of a large database takes hours; the sums are remembered afterwards).

## Building

The input is a protein FASTA in **Kaiju's prepared form**: each record is one line `>accession_taxid`
without a description (the taxid in the given `nodes.dmp`) and the whole sequence on one line in upper
case, only the 20 amino acids. `kaiju-convertNR` and `kaiju-makedb` write this form, and so do MetaPool's
own nr_euk and viruses builders. Any other file is refused with the first record that does not fit, and
nothing is left behind.

The build (`database/lean_build.py`, called by `database/manager.py`) is the disk-saving one:

1. The split assigns every whole record to the part with the smallest residue total so far (records keep
   their order) and writes only the packed proteins; each part's FASTA digest is recorded.
2. One part at a time, its FASTA is written again from the packed proteins and checked by that digest,
   `kaiju-mkbwt` reads it, the FASTA is removed, `kaiju-mkfmi` builds the index. Before each `kaiju-mkbwt`
   its threads are lowered until the forecast of its peak memory fits what Linux has available then
   (`database/sizing.mkbwt_peak_bytes`: the peak grows with the threads); when one thread does not fit, the
   build stops before that index, saying how much memory it needs. The threads each part got are recorded
   (`mkbwt_threads_by_part` in the provenance).
3. The index header is checked against the part, the engine and taxonomy are checked once more, and the
   package appears by one rename.

A stopped or failed build keeps its staging (`.<id>.lean-building`); the same call continues it, checking
everything an earlier run left by SHA-256 (a damaged index is built again alone). How many parts:
[database_sizing.md](database_sizing.md). No part gets one of the lengths at which Kaiju 1.10.3 shortens some matches
([kaiju_last_letter_bug.md](kaiju_last_letter_bug.md)), and every part is tried for it.

From the window («Database & runtime» → «Build database…») the Linux worker builds it from Windows files: it
copies and pins the sources, and the package keeps their receipts.

## Other ways in

- **nr_euk from NCBI nr BLAST volumes:** `scripts/build_nr_euk.py` ([nr_euk_build.md](nr_euk_build.md)).
- **nr_euk from an existing Kaiju index:** `scripts/nr_euk_from_fmi.py` restores the proteins from the
  `.fmi` ([nr_euk_from_fmi.md](nr_euk_from_fmi.md)); `scripts/import_kaiju_index.py` uses a ready index
  as a one-part database.
- **RefSeq viral:** `scripts/build_viruses.py` ([viruses_build.md](viruses_build.md)).
- **The tiny example** («Install tiny example»): 66 artificial proteins as 1, 2 or 3 parts, for trying the
  program; not a proof of anything about real data.

## Kaiju builds

Every job also pins its Kaiju build: a versioned folder with `engine.json` (the upstream version and
commit, the patchset, every executable and runtime file with its SHA-256). The Linux packages carry three
builds: upstream, MEM v2 (`global-search-mem-lengths-v4`) and Greedy frontier v7 (`global-search-greedy-frontier-v7`). Both
read each part's index in place, and walk past the last suffix-array checkpoint of an index where the index does not hold it.
The patches, and the earlier ones they grew from, are in `patches/kaiju/` ([README](../patches/kaiju/README.md)).
