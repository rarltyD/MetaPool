# Index lengths at which some matches come out shorter (Kaiju 1.10.3)

Every check of MetaPool compares it with Kaiju on the whole index, so a case where the whole index and its parts did not agree had to
be understood to the end. This page is what came of it: at certain lengths of an index, about one in 508, Kaiju 1.10.3 does not
extend some matches on the last letter of the alphabet. It gives the cause, a correction of one line for Kaiju's authors, and what
MetaPool does so that no database of its own has such a length. The newest indexes on Kaiju's download page have none either.

## The cause

- **Where:** `bwt/fmicommon.h`, `fmi_chpt_value_with_dir`, and `makeIndex_common` in the same file.
  - The FM index keeps absolute counts every 2^16 letters (`index1`) and 16-bit counts relative to them every 256
    letters (`index2`).
  - `makeIndex_common` puts the letter starts (the C array) into the **last row of `index1`**, `index1[N1-1]`.
  - The last row of `index2` is a virtual checkpoint at the end of the BWT, relative to `index1[N1-2]`.
  - For a position in the upper half of a 256-block (`fmi_direction` = +1) the lookup uses the next checkpoint,
    `chpt2 = (k>>8)+1`, and `chpt1 = chpt2>>8`.
  - When that virtual checkpoint falls on a 2^16 boundary, `chpt1 = N1-1`: the letter starts are read as counts,
    and the count misses every letter before the last 2^16 block.
- **When:** for a BWT length L (the protein letters plus one separator per protein, the first 8 bytes of the `.fmi`)
  with **L > 65536 and (L mod 65536 ≥ 65408 or L mod 65536 = 0)**; the second case goes through `fmi_direction`
  = −1 at k = L. That is about one length in 508. In the first 2^16 block the missing counts are zero, so there is
  no error.
- **Why the last letter:** `InitialSI` gives the last non-empty letter the interval `[C[Y], L)`. `UpdateSI` asks
  `FMindex(c, L)`, which comes out too small, so the interval is empty and the match is not extended. Other letters
  are hit only where an interval reaches the last 128 rows.
- **The report's index fits:** 118,582,295 letters + 300,000 proteins = L = 118,882,295, and L mod 65536 = 65,527.
  The «SLEN 121,582,305» below is another number printed by `kaiju-mkbwt`, not the BWT length.
- **The fix, one line, no change of the index format** (so the indexes built so far become right):
  ```c
    chpt1 = chpt2>>(ex1-ex2);
  + if (chpt1 > f->N1 - 2) chpt1 = f->N1 - 2;  /* the last row of index1 holds the letter starts */
  ```
  MetaPool does not patch Kaiju's search: «Whole index (Kaiju)» must stay plain Kaiju, the reference.
- **Checked:**
  - `tests/runtime/check_kaiju_fmi_probe.sh`: Kaiju's own
    `compactfmi.c` over random letters of 18 lengths gives wrong counts exactly at the 9 lengths of the rule,
    including 118,882,295; with the fix it gives none;
  - `tests/runtime/check_kaiju_end_of_bwt.py` with the pinned `kaiju-mkbwt`/`kaiju-mkfmi`/`kaiju`: the error at
    131,000, 196,480, 196,607 and 196,608 (all 100 pieces on Y shorter, none on A) and not at 65,000, 65,537 or
    275,169, nor in the first block (65,408…65,536); the rule predicts all 13 lengths.
- **For MetaPool:**
  - MEM and Greedy over parts use the same `FMindex` (the patched builds share `compactfmi.c`), so a *part* in the
    window gives wrong answers too, and a *monolith* in the window gives a wrong reference.
  - `scripts/check_last_letter.py` also reads each part's L from its header and says whether the rule
    applies (`error_by_the_rule`, next to the query test).
  - The six parts of nr_euk 2026 are not in the window (L mod 65536: 54,952; 2,543; 50,768; 64,222; 10,649;
    65,022), and neither is RefSeq viral, release 237.
  - **No builder makes such a part, and admission refuses one.** The split keeps its rule
    (each protein to the part with the fewest letters) unless that leaves a part in the window; then it splits again
    so that no protein ever lands a part there (`manager.PARTITION_V2`). A part that still would be in it, or one left
    empty, stops the build. `DatabaseCatalog.pin` refuses a database with such a part, naming it and this check
    (`check_last_letter.py` alone may open it). It also refuses a Kaiju 1.10.3 database whose index format is not the
    audited one, whose lengths it cannot read (MetaPool never wrote another format). `database.json` records each part's L and the L of one whole index
    of all the proteins (`kaiju_end_of_bwt`): where that whole index is in the window, plain Kaiju on it is the wrong
    reference, and the database says so. nr_euk 2026 as a whole: L = 390,076,549,468, L mod 65536 = 51,548 (outside).
- **The released indexes (looked at in November 2026):** the newest index of each kind on the Kaiju downloads page is outside
  the window, nr_euk 2023-05-10 among them: L = 130,324,395,030, L mod 65536 = 29,718.
  - `tests/runtime/check_kaiju_index_headers.py` read each `.fmi` header from the `.tgz` on Kaiju's server, streamed
    only that far; `mpfmi info` on the downloaded nr_euk index says the same L, size and counts.
- **L = 512.** A second, smaller case in the same file:
  `alloc_FMI_common` takes one `index2` row off with `if (f->N1<<ex2 == bwtlen) f->N2 -= 1;`, where `N2` was meant.
  `N1 << 8` equals L only at L = 512 (`N1 = ((L-1)>>16)+2`), so only an index of 512 letters (proteins plus
  separators) is hit: it holds two `index2` rows, and a count in the upper half of the last 256-letter block, or at
  the end of the BWT, reads a third that does not exist (whatever lies after the row array in Kaiju's own reader).
  The rule includes it (`database.format.kaiju_end_of_bwt_error`), so no builder makes such a part and
  admission refuses one; the in-place reader of the patched builds refuses such a file too (`index2` must have `((L-1)>>8)+2`
  rows). Real parts are millions of letters long.

## In short

In some Kaiju indexes (`.fmi`), rows that start with the last non-empty letter of the index's alphabet are
not extended to the left. Usually that is `Y` (the alphabet `ACDEFGHIKLMNPQRSTVWY` of `kaiju-makedb`, and
`protein` in MetaPool, where the trailing `X` is empty). In MEM mode the search runs right to left, so for a
fragment end on `Y` Kaiju finds a match of length 1 instead of the real one. The final matches come out
shorter, and sometimes with another taxid. Rare false matches «longer than the real one» (about 60 per 448
thousand ends) occur on other letters too.

An example (`r29`, the protein `WP_186402955.1` from nr, October 2026):

| Index | Kaiju's answer (plain, `-a mem -v`) |
|---|---|
| whole, 300,000 proteins | `C 165697 18 … DVRTAFADPAAPHVDPAR` |
| part 1 of 3 (the same proteins, 99,678 of them) | `C 165697 20 … DVRTAFADPAAPHVDPARYY` |

The string `…PARYY` is in the protein. The whole index does not find it: the length at the end on `Y` is 1.

## How it was established

Every experiment used the unchanged Kaiju 1.10.3 (the build `1.10.3-upstream-linux-ubuntu24-v1`); the
proteins are the output of `kaiju-convertNR` for the volumes nr.001 and nr.100.
- **It depends on the size, not on the content:**

  | Index | Result |
  |---|---|
  | the first 100/150/200/250/275 thousand proteins (up to 108.8 million amino acids) | correct |
  | the first 300 thousand (118.6 million amino acids, SLEN 121,582,305) | error |
  | the first 100 thousand + numbers 150,001–300,000 (98.8 million) | correct |

- **It does not depend on the build settings:** `-n 1` and `-n 4` give the same `.fmi`; `-e 5` and a
  20-letter alphabet do not remove the error.
- **It is the last letter of the alphabet:** with the alphabet `…VYW` (the last one `W`) the error moves to
  ends on `W` (7,746 cases) and disappears from `Y`.
- The letter-encoding tables in the `.fmi` of a good and a bad index are the same. The most likely place is
  the count of a letter's occurrences at the very end of the BWT (`FMindex` with `k = bwtlen`,
  `bwt/compactfmi.c`, the checkpoints of `fmicommon.h`): the interval of the last letter ends exactly at
  the end of the BWT. The exact line: see «The cause» above.

## What it means

- **For MetaPool.** A «parts = monolith» comparison makes sense only where the monolith itself is not wrong.
  So the medium check of MEM v2 was done on 108.8 million amino acids; there the monolith's lengths equalled
  the parts' at all 447,512 ends. MetaPool's parts are small and were correct in these experiments. The
  builder never lets a part land on a «bad» size, and a database with such a part is refused.
- **For plain Kaiju and nr_euk.** The official nr_euk 2023 index is not affected (L mod 65536 = 29,718), and neither
  is the newest index of any other kind on the Kaiju downloads page. An index that a user builds can be,
  about one size in 508.
- **For the Kaiju developers:** the cause, a one-line fix and a probe are above; the author of MetaPool will report
  them to Kaiju's authors.

## Reproducing it

```bash
# out.subset.faa — kaiju-convertNR for nr.001 + nr.100 (the prot.accession2taxid table, 23.10.2026)
awk '/^>/{c++} c<=300000' out.subset.faa > s.faa
kaiju-mkbwt -a protein -n 4 -o s s.faa && kaiju-mkfmi s
printf ">q1\nDVRTAFADPAAPHVDPARYY\n" > q.faa
kaiju -t nodes.dmp -f s.fmi -i q.faa -p -a mem -m 11 -x -v   # length 18 instead of 20
```

## Checking a MetaPool database

`scripts/check_last_letter.py` checks every part of a finished database: random 24-letter pieces of the
part's own proteins that end on `Y`, and as many on `A` (the control), are searched by plain Kaiju 1.10.3
(`-a mem -p -X`) in the part's index. Every piece is in the part, so the correct answer is its full length.
A part with the error gives short `Y` answers with full `A` ones.

```bash
~/metapool-wsl-runtime-vN/runtime/python/launch-python -B scripts/check_last_letter.py \
    --database ~/metapool-wsl-runtime-vN/databases/nr_euk_2026_11_04 --out ~/last-letter-nr_euk_2026
```

Each part's index loads once (the memory of a search on that part, parts in turn). The database is not
changed; the report is `summary.json` in `--out`. Exit code 0 — no part is affected.

- **SEG.** In Kaiju 1.10.3 the low-complexity filter is on by default (`-X` turns it off): without `-X`
  7–9 % of the pieces «were not found» on any letter.
- **Verified:** on 8 sizes from the medium database's proteins (108–125 million
  letters) there are no false alarms. The error itself did not appear at these sizes, so it is not yet shown
  in practice that the check catches it — that needs the 300k set of this report (not kept) or a part where
  the error occurs.
