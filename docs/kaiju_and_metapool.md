# Kaiju and MetaPool

MetaPool is not a new classifier. It runs Kaiju 1.10.3, by Peter Menzel and Anders Krogh, over a protein db split into parts and
gives the answer Kaiju gives on the whole index, on a computer whose memory holds a part but not the whole. This page says what
each of the two is for, how the code of Kaiju is used in MetaPool ([code_structure_kaiju.md](code_structure_kaiju.md),
[code_structure_metapool.md](code_structure_metapool.md)), and what MetaPool does not have.

## Side by side

| | Kaiju 1.10.3 | MetaPool |
|---|---|---|
| What it is | the classifier: reads → taxon, by protein matches (MEM or Greedy) against an FM-index | a coordinator around that classifier for a db in parts, with a window and a command line |
| The search | MEM, Greedy with BLOSUM62, SEG, E-value | Kaiju's: its code searches each part, and the decisions that need every part are replayed by `mpmem` / `mpgreedy` |
| Result | `kaiju.out` | the same status, taxid and score or length for every read, written as `kaiju.out` too |
| The db | one index of all proteins; `kaiju-makedb` makes it from many sources, and ready ones can be downloaded | a folder of parts, an index for each; made by MetaPool's builders from NCBI's data, a ready Kaiju index or a protein FASTA ([database_packages.md](database_packages.md)) |
| In memory | the whole index | one part, or as many as the RAM limit allows |
| A run | one command | a job that can be stopped and resumed, with everything it used pinned by SHA-256 |
| Several samples | `kaiju-multi`, with one load of the index | a batch searched as one stream and split again: the answers of one sample at a time |
| Tables and charts | `kaiju2table`, `kaiju2krona`, `kaiju-addTaxonNames` | runs these programs and KronaTools; adds organism groups, a report and the comparison of samples |
| Interface | command line | a window in ten languages, a command line |
| Platforms | Linux, macOS (source, Bioconda) | Windows 10/11 with WSL 2, and Linux (x86-64; checked on Ubuntu 24.04) |
| Written in | C++11, C, Bash, Perl | Python 3.12 (standard library only), C++17/20, small patches of Kaiju |
| Licence | GPLv3 | GPL-3.0-or-later |

## Which one to take

**Kaiju itself**

- when the whole index fits in the memory: it is simpler, and one search of the whole index is faster than a search of its parts;
- for reads that are proteins already (`kaiju -p`), for `kaijux` and `kaijup`, for the matched taxa, accessions and fragments of `kaiju -v`;
- for the other databases of `kaiju-makedb` (RefSeq, proGenomes, fungi, plasmids, RVDB…) as they are;
- on macOS, or from Bioconda.

**MetaPool**

- when the index is larger than the memory;
- on Windows;
- when a window, a RAM limit, or stopping and resuming a long analysis is wanted.

MetaPool can also run plain Kaiju on a whole index that fits: the method «Whole index (Kaiju)».

## How the code of Kaiju is used

| Part of Kaiju | In MetaPool |
|---|---|
| `kaiju.cpp` + `ConsumerThread` (the search) | on a whole index it runs unchanged; for parts a patch adds options, off by default, that write out what the search has found: `-W`, `-Y`, `-Q` (MEM) and `-P` (the prepared Greedy queue) |
| `bwt/` (`greedyExact`, `maxMatches`, FM-index) | the worker for Greedy (`greedy-frontier-v7/worker.cpp`) calls the same functions on a part; `mpmem` and `mpgreedy` replay the decisions that need every part (early stops, longest seeds, ties, limits) |
| `Config` limits (20 intervals, 21 taxa, E-value with `db_length`) | kept: applied in the suffix order of the whole db and with its whole length |
| `mkbwt` / `mkfmi` | make the index of every part (without `-s`, every record kept) |
| `readFasta` rules (taxid after the last `_`, alphabet) | a FASTA is checked by the same rules before a build |
| `kaiju-convertNR`, `kaiju-gbk2faa.pl` | used by the builders (`scripts/build_nr_euk.py`; `database/genbank_proteins.py` follows the rules of `gbk2faa`) |
| `kaiju2table`, `kaiju2krona`, `kaiju-addTaxonNames` | run on the final `kaiju.out` |
| `kaiju-mergeOutputs` | not used: it joins the results of two runs, and a db in parts needs more than that (next section) |
| `kaiju-multi` | MetaPool has a batch of its own |

## Why parts need more than a merge

Kaiju's decisions depend on the whole index: MEM stops a query end when a match starts at position 1; Greedy takes
only the longest seed per query end over the whole index; equal matches are capped at 20 SIs and 21 taxids in suffix
order before the LCA; E-value uses the length of the whole index. So the final answers of separate parts, merged by
«best score, then LCA», differ from the monolith — the first experiment found 84 of 168 comparisons with differences,
for MEM and Greedy alike ([equivalence_report.md](equivalence_report.md)). MetaPool therefore collects, from every
part, the facts Kaiju's decisions need (lengths per query end, intervals, occurrences in suffix order) and replays the
decisions once over all parts.

What has been checked:

- MEM over parts = the monolith on the test sets (every part order) and on a real database: nr_euk 2023 in 47 parts,
  1,593,565 reads, 0 differences in status and taxid.
- Greedy over parts = the monolith on 328 native comparisons / 3,244 objects, including E-value boundaries to one ULP,
  and on the medium database at every release; C++ `mpgreedy` = Python `greedy_replay` on 306 random cases.

## Where the two can differ

There are two cases. Both depend only on the size of an index, both are rare, and none of the newest indexes on Kaiju's download
page has either of them (read from their headers, November 2026). The search over parts is touched by neither.

1. **The length of an index**, that is its letters and one more for each protein. When it is more than 65,536 and, divided by
   65,536, leaves 0 or at least 65,408 (about one length in 508), some matches that end in the last letter of the alphabet,
   usually Y, come out shorter. MetaPool's builders cut the parts so that none has such a length, and a db with such a part is not
   taken. When the *whole* db would have such a length, `database.json` says so: there a whole-index run and a run over parts can
   differ. The cause and a correction of one line: [kaiju_last_letter_bug.md](kaiju_last_letter_bug.md).
2. **The number of its proteins.** When it is a multiple of 32, and the length of the index is not, some 32 places of one protein
   are taken for places of the first protein of the index, so a read that matches exactly there gets that protein's taxon. The
   search over parts has the places where they are; the method «Whole index (Kaiju)» runs Kaiju as it is.

The author of MetaPool will write to Kaiju's authors about both.

## What MetaPool does not have

| | Now | Possible step |
|---|---|---|
| Protein reads (`kaiju -p`) | only DNA reads (FASTA/FASTQ) | pass `-p` through the profile and the coordinators; check against the monolith |
| `kaijux` / `kaijup` (best database sequence without taxonomy) | not available | not planned |
| The verbose columns 5–7 of `kaiju -v` (matched taxids, accessions, fragments) | MetaPool's `kaiju.out` has columns 1–4 | export the coordinators' final occurrences as these columns |
| Builders for the other sources of `kaiju-makedb` | nr_euk and viruses have builders; the others come in as a prepared FASTA or a ready `.fmi` | a builder for each, or a documented path from `kaiju-makedb` |
| macOS | Windows (its Linux part in WSL) and Linux ([linux.md](linux.md)) | not planned |
| Bioconda or an installation in one line | an archive with an offline installer | later |
| Kaiju versions after 1.10.3 | everything is pinned to 1.10.3; the patches and the replay follow its code | a new version needs its own patches and the full matrix against its monolith ([kaiju_update.md](kaiju_update.md)) |

What a db in parts costs:

- MEM loads each part once, several parts at once when the limit allows; a part of ~100 GB takes minutes to load.
- Greedy asks every part many questions per read; when the parts do not all fit the limit it runs by levels, with
  several passes over the parts.

What is still open in MetaPool itself:

- The comparison with a whole index of a large database was made for MEM, on nr_euk 2023; for Greedy it is still to be made.
- GitHub runs the unit tests; the checks against the monolith need WSL and Kaiju builds, and run before each release, not on every push.
- The window's translations are made by a machine; eight languages have not been read by native speakers.
- `gui/app.py`, the main window, is one large module.
