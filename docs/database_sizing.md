# How many parts a database should have

## The main rule

**Every read is searched in every part.** Searching one part costs almost as much as searching the whole
database (an FM-index: the time depends on the match length, not on the database size). So the work of an
analysis grows **in proportion to the number of parts**:

| nr_euk 2023 (index 187 GB) | Work compared with the whole index | MEM per sample (1.6 million pairs) |
|---|---:|---:|
| 47 parts of ~4 GB | ×47 | ~7–8 h (measured) |
| 4 parts of ~47 GB | ×4 | ~40 min (estimate) |
| 1 part (the whole index) | ×1 | ~2.5 min (monolithic Kaiju, measured) |

**Parts should be as large as the memory allows.** Several parts in memory at once only hide the
loading; they do not reduce the work.

## Memory

- Searching one part: ~**1.2 ×** its index.
- Building one part: ~**2.25 ×** its index (~9 GB for a 4 GB index).
- Reserve: 8 GiB or 10 % of the memory (whichever is larger), but never more than half of it.
- An index ≈ 1.44 bytes per amino acid ≈ 1.37 × the protein FASTA.

## Recommendations (`src/metapool/database/sizing.py`)

| PC memory for analyses | nr_euk 2023 (187 GB), built on a large PC | Built on the same PC |
|---|---|---|
| 64 GB | 4 parts of ~47 GB | 7 parts of ~27 GB |
| 128 GB | 2 parts of ~94 GB | 4 parts of ~47 GB |
| 256 GB (WSL ~236 GB) | **1 part** — the ready Kaiju index | 2 parts of ~94 GB |

NCBI nr 2026 (an index of ~400 GB by estimate, if the FASTA is ~300 GB): 2–3 parts on 256 GB, 9–10 parts on
64 GB (better built on a large PC).

The «Build database…» dialog fills in the recommended number of parts for the PC's memory. Building nr_euk
from an `.fmi`: `scripts/nr_euk_from_fmi.py --target-ram-gb 64`.

## Many samples

Put the samples **into one job** (a batch): the parts load once for all samples (as `kaiju-multi` does), and
the work grows only with the number of reads.

## Checking Kaiju

Every part (and a ready index) is tried with matches on the last letter of the alphabet before it is published: at some lengths of
an index they come out shorter (`docs/kaiju_last_letter_bug.md`). If a part has such a length, build with another part size.
