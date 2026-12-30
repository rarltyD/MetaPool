# MetaPool: requirements and what to do on an error

MetaPool is a window around Kaiju 1.10.3. On Windows the search runs in a separate Linux system (WSL 2), and this page is
about that; for a computer that runs Linux itself see [linux.md](linux.md) (the memory and the limits are the same).
A large database is split into parts; every read gets the answer whole-index Kaiju gives.

## Computer

| | minimum | good |
|---|---|---|
| Windows | 10 or 11, 64-bit, WSL 2 | 11 |
| RAM | 64 GB for nr_euk 2023 (parts of ~5 GB); 16 GB — small databases only (viruses) | 256 GB for nr_euk 2026 (a part needs ~112 GiB) |
| CPU | 4 cores | 16+ |
| GPU | not needed | — |

- **Disk:** the MetaPool Linux disk holds every database. nr_euk 2023 from a ready Kaiju index — ~190 GB
  of index + ~140 GB of MetaPool database; building a fresh nr_euk 2026 — up to ~1 TB during the build
  (`docs/nr_euk_build.md`). Put the Linux disk on a large drive:
  `Install-MetaPool.cmd --location E:\MetaPool\wsl`. Drive C: is not suitable for databases.
- **WSL memory:** by default WSL takes half of the PC's memory. If that is too little —
  `%USERPROFILE%\.wslconfig`: `[wsl2]` and `memory=…GB` (about 85 % of the memory), then
  `wsl --shutdown`. Do not give Linux all of it: Windows needs at least ~16 GB (the installer warns otherwise).
  The window says «The limit is above the Linux memory» when the limit does not fit.
- **Internet:** the installation works offline; building a database from NCBI needs the internet.

## The RAM limit

The limit is how much memory the search may take (Kaiju and the merging tools together). MEM searches as
many parts at once as fit in the limit; Greedy searches all parts at once if they fit, otherwise by levels
(one part, or several within the limit). A job that does not fit is refused at once with the GiB it needs;
one that exceeds the limit while running stops and keeps its finished parts. Keep the limit below the Linux
memory (leave ~10 % to the system).

## If something goes wrong

1. **A job stopped** (an error, a PC shutdown, «Stop») — finished parts are not lost. In the window:
   «Resume» (the «Jobs» tab); on the command line: `metapool resume RUN --out FOLDER`.
2. **The window does not connect to Linux** after a Windows/WSL update — run
   `Install-MetaPool.cmd --update` from the MetaPool folder (databases are kept).
3. **«INSTALLATION STOPPED»** — do not fix anything by hand; keep the text and the `work\install-…`
   folder for the report of the problem ([CONTRIBUTING.md](../CONTRIBUTING.md)).
4. **Never** run `wsl --unregister MetaPool-Ubuntu-24.04`: it deletes the Linux disk with every database.
5. Every analysis has its run log — `run_log.txt` in the results folder (time, memory, versions);
   it belongs in the report too.

## What is verified

- Parts = whole-index Kaiju for MEM and Greedy (single-end and paired reads, batches of samples, 2,000 real
  Nanopore reads) on small and medium databases (up to 110 million residues) and on the RefSeq viral database;
  MEM also on nr_euk 2023 in 47 parts ([equivalence_report.md](equivalence_report.md)).
- Stopping and resuming jobs; the portable Linux disk on an SSD; the update of an installed version.
- All this on the author's own machines: a laptop, and a server with 256 GB of RAM for nr_euk.
- At certain lengths of an index some matches come out shorter ([kaiju_last_letter_bug.md](kaiju_last_letter_bug.md)); MetaPool's
  builders avoid them. To check a database: `scripts/check_last_letter.py`.
