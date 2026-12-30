# A MetaPool database from a ready Kaiju index (`kaiju_db_nr_euk.fmi`)

A database downloaded from the Kaiju website is only an index (`.fmi`) and a taxonomy (`nodes.dmp`,
`names.dmp`); there is no protein file. MetaPool splits a database into parts and needs the proteins. The
index holds the whole text, so the proteins can be restored.

- The tool: `native/fmi_extract/mpfmi.cpp` (the package `mpfmi-v2-linux-ubuntu24-v2`); it
  refuses an index whose tables point outside it.
- The whole path: `scripts/nr_euk_from_fmi.py` (restoring → an ordinary MetaPool database of parts →
  trying the parts with matches on the last letter, [why](kaiju_last_letter_bug.md)).
- A database keeps its proteins once — the packed `proteins/`, which MEM and Greedy read;
  the builder deletes the part protein files and writes no ledger.

## What is in the nr_euk 2023 file (checked 27.10.2026)

| | |
|---|---|
| size of the `.fmi` | 186,913,335,961 bytes |
| proteins | 321,502,795 |
| amino acids | 130,002,892,235 |
| alphabet | `*ACDEFGHIKLMNPQRSTVWY` (no X) |
| BWT (1 byte per letter) | 130.32 GB |
| FM-index tables | 21.72 GB |
| suffix array sample | 24.38 GB (not needed for restoring) |
| protein names | 6.64 GB (like `ULQ37606.1_2697049`) |
| proteins with no letters | present (protein no. 0 has length 0) |

The sum of the sections equals the file size byte for byte.

## How the proteins are restored

- Kaiju itself can take a protein out of the index (`retrieve_seq` in `src/bwt/bwt.c`): from row
  `seqTermOrder[s]`, take `seqlengths[s]` LF steps (`FMindexCurrent`). `mpfmi` does the same for every
  protein in 16 threads.
- The LF function is rewritten with flat tables (Kaiju allocates a separate block for each of the 509
  million checkpoints — another ~25 GB). A self-test compares it with Kaiju's function on **every** row of
  the index.
- **Order.** `kaiju-mkbwt` numbers the proteins by text (`SortSeqs`), and the terminators in the order the
  file was read: `seqTermOrder[s]` is protein s's original position in the FASTA. The proteins are written
  in the original order; that order decides between equal matches, so MetaPool's global numbers equal the
  monolith's.
- **Checks for every protein:** only alphabet letters inside; exactly at its length — a terminator; that
  terminator's rank equals the protein's number; `seqTermOrder` is a permutation; the sum of the lengths =
  the BWT length − the number of proteins.
- **Empty proteins** (`--skip-empty`) are not written: they find nothing, are not part of Kaiju's database
  length (`db_length = bwt->len - nseq`, `Config.cpp`), and the order of the other proteins does not change.

## Verified

| Check | Result |
|---|---|
| `mpfmi`'s LF against Kaiju's `FMindexCurrent`, every row of 4 indexes (218 million rows) | the same |
| the restored FASTA against the original (a monolith of 275,000 proteins and three parts) | byte for byte the same |
| `kaiju-mkbwt` + `kaiju-mkfmi` on the restored FASTA against the original `.fmi` (4 indexes) | byte for byte the same |
| an index with three empty proteins: restored without skipping / with `--skip-empty` | the file with them / the original file, byte for byte |
| Kaiju on the index with and without empty proteins, 3,500 reads: MEM, Greedy `-e 3 -E 0.01`, Greedy `-e 5 -s 75 -E 0.001` | the same (2,966 / 2,940 / 2,924 classified) |
| the whole script on the medium database's index → a 3-part MetaPool database | 54 s; the FASTA = the original; every part passed the Y check |
| MetaPool jobs on that database against the monolith on the **original** index, 3,500 reads | MEM and Greedy the same |
| the real `kaiju_db_nr_euk.fmi`: 6 proteins across the index | every check passed |

## Resources for nr_euk 2023

- **Memory:** restoring keeps the BWT and the tables — **~167 GB**, so a PC with 256 GB of RAM,
  ~230 GB of it for WSL (`.wslconfig`). Kaiju itself needs at least 187 GB on this index (plus ~25 GB of small table
  blocks).
- **Disk:** peak ~660 GB during the build, the finished database ~335 GB.
- **Time (measured on such a PC with an external SSD, 29.10–01.11.2026):** ~78 h in all: restoring ~4.5 h,
  splitting with packing ~22 h, indexes ~23 h, the hash check ~3.5 h.
- **Hashes:** the script writes them into the worker's journal
  (`~/.local/share/metapool/file-hashes.txt`) and as its last step pins the database the way a job does; the
  first job does not check the database again, even if the window was open during the build.

## Running it

```bash
~/metapool-wsl-runtime-v1/runtime/python/launch-python -B /mnt/e/MetaPool-1.0/scripts/nr_euk_from_fmi.py \
  --fmi /mnt/e/nr_euk_2023/kaiju_db_nr_euk.fmi --nodes /mnt/e/nr_euk_2023/nodes.dmp \
  --names /mnt/e/nr_euk_2023/names.dmp --work /mnt/e/work --db-id nr_euk_2023 --threads 16
```

After a restart the finished steps are not repeated. The report:
`/mnt/e/work/nr_euk_from_fmi.nr_euk_2023.json`. The proteins are restored to `<index>.faa.partial` in the work folder
and get the name `<index>.faa`, with a receipt beside it, once they are all there; a FASTA of that name without the
script's receipt is somebody else's file: the script stops and does not touch it.
