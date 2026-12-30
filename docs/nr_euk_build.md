# Building a fresh nr_euk (nr 2026) on one disk

`scripts/build_nr_euk.py` builds nr_euk from today's NCBI nr straight into a MetaPool database. The protein
selection is the same as `kaiju-makedb -s nr_euk`: the unchanged `kaiju-convertNR` of Kaiju 1.10.3 with
`kaiju-taxonlistEuk.tsv` and `kaiju-excluded-accessions.txt`. NCBI no longer publishes `nr.gz`, so nr is
read from its BLAST volumes (`nr.000…nr.181`).

## How big (nr of 04.11.2026)

nr: 1.21 billion proteins, 453 billion amino acids, 182 volumes, ~380 GB to download. Volume archives stay
on the disk briefly: up to 32 at once (~3 GB each, the first 49 GB); a volume is deleted once processed.

| | nr_euk 2026 (as built on a PC with 256 GB of RAM, 16.11.2026) |
|---|---:|
| Amino acids | 389.0 billion (nr_euk 2023 — 130; the early estimate of 245–272 was wrong) |
| Proteins | 1,087 million (85 % of the letters are bacteria) |
| nr_euk FASTA | 414 GB |
| Kaiju index | ~560 GB |
| Parts for a 256 GB PC | **6** of ~93 GB (as many as the build memory allows) |
| Packed proteins | ~272 GB (3 letters per 13 bits; one letter per byte would take ~450 GB) |
| **Disk peak** (the last part) | **~910 GB** |
| The finished database | ~832 GB |

The proteins are stored three letters per 13 bits (`src/metapool/results/residue_codec.py`).

The peak is so small because the build saves disk (`src/metapool/database/lean_build.py`):

- the fresh nr_euk FASTA (~414 GB) is deleted right after the split — it can be written again from the
  packed proteins (checked by SHA-256);
- parts are built one at a time: a part's FASTA is written from the packed proteins and deleted before
  `kaiju-mkfmi`, and the `.bwt/.sa` after it.

The finished database is the same as the ordinary builder's from the same FASTA: the same parts, indexes
and proteins byte for byte (verified, see below).

## Before the build

1. **Finish the analyses** and close the MetaPool windows: the build takes all of the PC's memory.
2. **WSL memory.** Give Linux most of the PC's memory: `[wsl2]` and `memory=…GB` in `%USERPROFILE%\.wslconfig`
   (about 85 % of the RAM; 224 GB on a 256 GB PC), then `wsl --shutdown`.
3. **Space.** The build needs up to ~910 GB inside Linux. The Linux disk is one file, `ext4.vhdx`, that grows to the
   build's peak and does not shrink by itself, so the Windows drive has to hold it. Space that databases deleted
   inside Linux have left is used again.

   The script finds `ext4.vhdx` itself and checks the space both inside Linux and on the Windows drive
   before it starts; if there is too little, it stops with «Not enough disk» / «Not enough space on the
   Windows drive» and starts nothing.

## Download speed and where to download from

One database — one nr release. The NCBI server (`ftp.ncbi.nlm.nih.gov`) replaces all volumes with a new
release from time to time (the 04.11 release was posted on 09.11), and it serves slowly: **~0.25–0.5 MB/s
per connection** whatever the internet (measured on two PCs, November 2026). With 4
connections that is ~1 MB/s — more than a week for the whole nr, with a risk of not finishing before the
next release.

So there is a second source — **NCBI's copy in Google Cloud** (`--source cloud`):

- the same release: the script finds the folder whose nr has the same date, the same number of proteins
  and letters and the same volumes as the started build (for the 04.11 release — `2026-11-10-01-05-01`);
- the dated folder does not change: a new release on the NCBI server no longer interrupts the build;
- a volume's files are stored as they are (no archive), each with its MD5 — the script checks every file;
- before the cloud is used, one whole volume is taken from the NCBI server (its archive's MD5 is known from
  the start of the build) and compared with the cloud by the MD5 of all three files; NCBI-server archives
  already on the disk are also checked against the cloud as they are read;
- more has to be downloaded (the files are not compressed: ~4.1 GB per volume instead of ~2.9), but the
  speed is several times higher: 2–3 MB/s on a home connection.

The source can be changed in the middle of a build — everything downloaded and processed is kept:

```powershell
.\tools\Build-nr_euk.cmd --source cloud --downloads 8
```

The choice is remembered: after that a double-click is enough. Back to the NCBI server: `--source ncbi`.
Every 5 minutes the log shows the speed of each file.

## Starting it

Double-click **`Build-nr_euk.cmd`** in the folder `tools` of the MetaPool folder.
Options are rarely needed; they go after the name in PowerShell from this folder (with `.\` in front), for
example `.\tools\Build-nr_euk.cmd --parts 8`.

**Do not close the window:** the build runs while the window is open (window closed — the build stopped;
start it again — it continues). The log is `~/nr_euk_build.log` in Linux. A second builder window opened by
mistake harms nothing: it says «Another builder is already running» at once and closes (also when it
was given another `--work` folder but would make the same database).

While the build runs, **do not update MetaPool** (`Install-MetaPool.cmd --update`) and do not run analyses.

| Step | What | Time (estimate) |
|---|---|---|
| 1/5 | the taxonomy, the number → taxid table (`prot.accession2taxid.FULL`, 27 GB) — downloads together with the first volumes | by the internet speed |
| 2/5 | volumes 16 at a time: download (the next ones download while these are processed), read, `kaiju-convertNR`, append to the FASTA | by the internet speed + ~10 h |
| 3/5 | the number of parts by memory, the space check | minutes |
| 4/5 | the split (the FASTA is deleted), the indexes one by one, the «last letter» check | ~4–7 days |
| 5/5 | pinning the files (as the first job would) | ~1 h |

At the end: `Done: …/databases/nr_euk_2026_11_04 (6 parts, … GB)`. The database appears in the window's
«Database & runtime». The folder `~/nr_euk_build` can be deleted afterwards.

## If the PC switched off

Run `Build-nr_euk.cmd` again — it continues. The script remembers the first run's choices (the database
name, the number of parts, the table): `--parts` need not be repeated, a double-click is enough. What is
kept:

| Where it switched off | What is lost |
|---|---|
| downloading (the table, volumes) | nothing: it continues from the same byte |
| processing a batch of volumes | only that batch (its volumes are already downloaded) |
| the split (~8 h on the 256 GB PC: ~15 MB/s, 414 GB of FASTA; measured 20.11.2026) | the split starts again |
| **building a part's index** | **that part** (`kaiju-mkbwt` cannot continue); finished parts stay |

Everything written is first flushed to the disk (fsync). After a switch-off the packed proteins and the
finished indexes are read again and checked by SHA-256 (~20–30 minutes per start): a damaged index is
rebuilt by itself, the others are not. If the internet goes away, the script waits up to three days and
continues by itself.

A full disk stops the build with an error, and the same command continues it once there is room. `kaiju-convertNR`, `kaiju-mkbwt` and `kaiju-mkfmi` do not look
whether their writes succeed, so the builder writes the proteins itself and checks each index's length and sections. It also
checks the free space before it starts.

**Memory of `kaiju-mkbwt` grows with its threads.** On a PC with 256 GB of RAM (251 GiB in WSL), nr_euk 2026 in
6 parts (66.6 G letters, 181 M proteins per part), 15 threads: part 1 took 13 h and peaked at ~230 GiB;
part 2 was killed by Linux for lack of memory at ~250 GiB after 5.7 h (November 2026), and was built with 8. So the
builder lowers the threads of each `kaiju-mkbwt` to fit the memory available then, or stops before the
index with the memory it needs. If the PC switches off more often than a part takes to build, use more
parts: `.\tools\Build-nr_euk.cmd --parts 8` — each takes less time, but an analysis on more parts is slower.
**Better choose the number of parts before the first run:** another `--parts` later starts the indexes again
(the downloads and proteins are kept). During the build, better postpone Windows updates (Settings →
Windows Update → Pause) and turn off sleep.

## How to check how the build is going

In PowerShell; the commands only look and change nothing. Do not touch the build window
meanwhile.

1. Everything at once (the time, when Linux started, the build processes, the progress of the split, the
   finished indexes, the space in Linux, the last lines of the log):

   ```powershell
   wsl.exe -d MetaPool-Ubuntu-24.04 -u metapool --exec bash -c 'date; echo Linux started: $(uptime -s); ps -eo pid,etime,pcpu,rss,args --sort=start_time | grep -E build_nr_euk\|kaiju- | grep -v grep | cut -c1-120; for p in $(pgrep -f build_nr_euk); do for f in /proc/$p/fd/*; do case $(readlink $f) in *.faa) echo $(basename $(readlink $f)) $(grep ^pos: /proc/$p/fdinfo/${f##*/}) of $(stat -c %s $(readlink $f));; esac; done; done; S=$(ls -d ~/metapool-wsl-runtime-v*/databases/.nr_euk_2026_11_04.lean-building 2>/dev/null | head -1); [ -d $S/proteins ] && du -sh $S/proteins && ls -lh $S/indices; df -h / | tail -1; tail -n 12 ~/nr_euk_build.log'
   ```

2. The space on the Windows drives:

   ```powershell
   Get-PSDrive -PSProvider FileSystem | Format-Table Name, @{n='Free GB';e={[math]::Round($_.Free/1GB)}}
   ```

How to read it:

| What you see | What it means |
|---|---|
| `kaiju_db_nr_euk.faa pos: X of Y` | the split is running: X of Y bytes read (~15 MB/s) |
| `Building index part000N` in the log, `kaiju-mkbwt` or `kaiju-mkfmi` among the processes | part N's index is being built |
| `partN.faa pos: …` | part N's proteins are being written from the pack before its index |
| a file `part000N.fmi` in `indices` | part N's index is finished and survives a switch-off |
| `Linux started` later than the start of the process line in the log, or no process | there was a restart or a switch-off |
| no `build_nr_euk` process, and the last log line is not `Done: …` | the build is standing: double-click `tools\Build-nr_euk.cmd`, it continues |
| `Done: …/databases/nr_euk_2026_11_04 (6 parts, …)` | the database is ready |
| `Not enough …`, `fails the last-letter probe` or another error | delete nothing; see «Other cases» below |

Other cases:

- **«is already there and no build of MetaPool wrote it»** — the `--work` folder holds a `kaiju_db_nr_euk.faa` of
  something else (`kaiju-makedb`, say). It is left alone: give another folder, or move the file away.
- **NCBI published a new nr during the download** — the script stops: one database — one nr release. Delete
  `~/nr_euk_build` and start again (if NCBI is still posting files — in a few hours).
- **«fails the last-letter probe»** — a part has a length at which some matches come out shorter (`docs/kaiju_last_letter_bug.md`).
  The split avoids these sizes, so this should not happen; run it with another `--parts`: the old indexes are deleted, the
  proteins come back from the pack (checked by SHA-256), the split is new.
- **«kaiju-convertNR needs … and less memory is free»** — too little WSL memory (see «Before the build»);
  the script itself reduces the number of `kaiju-convertNR` running at once.

## Analysis on the new database

«New analysis» → the database `nr_euk_2026_11_04`, the Kaiju limit a little below the Linux memory
(200 GiB of 224): the window shows how many parts are held at once. A part needs ~112 GiB.

## Verified / not verified

- **The disk-saving build, the medium test database, the real Kaiju 1.10.3:** the disk-saving build and the ordinary builder gave the same 23
  files (3 indexes and the packed proteins) byte for byte; the build continued after a stop before
  `kaiju-mkfmi`; a finished index with one byte changed was found by SHA-256 and rebuilt; the FASTA written
  from the packed proteins equals the original.
- **The script after reading the volumes, through «switch-offs» (`kill -9`
  of the whole process group, no network):**
  - A: `--parts 3`, a stop in the second part, continued **without options** — the same 3 parts, the first
    not rebuilt, a second builder started meanwhile refused; the files equal an ordinary 3-part build;
  - B: after a stop — `--parts 2` with a truncated FASTA put in place: the old build replaced, the proteins
    written again, the files equal an ordinary 2-part build;
  - C: a byte changed in the packed proteins — refused, nothing published;
  - D: a FASTA shorter than the state records — stopped at once.
- **The real volume nr.181 (four runs of one folder):** the
  script's whole path — the MD5 of all 182 volumes at the start, the taxonomy, the download from NCBI,
  `kill -9` and continuing from the same byte, reading the volume, `kaiju-convertNR`, building 2 parts, the
  «last letter» check, publishing. Of the number → taxid table only its real beginning (the whole table
  would take ~30 h to download there).
- **Unit tests:** `tests/unit/test_lean_build.py`.
- **Reading the volumes** equals
  `blastdbcmd -outfmt %f -ctrl_a` byte for byte; volumes one by one give the same result as together.
- **The cloud:** the real volumes nr.180 and nr.181 — nr.181 from
  the NCBI server (checked against the cloud by the MD5 of three files), nr.180 from Google Cloud;
  processing, building 2 parts, the «last letter» check, publishing.
- **The whole build** from 182 volumes, in 6 parts, finished on a PC with 256 GB of RAM in November 2026, after
  interruptions.
- **Not verified:** the answers on this database against whole-index Kaiju (its index does not fit in 256 GB); a real power
  cut (`kill -9` was tested); a change of the nr release during the
  download (only the logic was tested).
