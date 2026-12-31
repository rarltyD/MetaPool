# MetaPool on the command line

The analyses of the window as one command: for a server, for batches of samples overnight and for
scripts. The command runs in the MetaPool Linux system with the same runtime as the window: the same
Kaiju builds, the same databases, the same job code — so the result is the same. Its runs also show in
the window's history.

## How to call it

- **Windows** (PowerShell or cmd, in the MetaPool folder): `.\tools\MetaPool-cli.cmd …`
- **MetaPool on Linux itself** ([linux.md](linux.md), in the MetaPool folder): `tools/metapool …`
- **Inside MetaPool's WSL system**: `scripts/metapool …`

Windows paths (`C:\folder\file`) work: the command reads them as `/mnt/c/…`. Put paths with spaces in
quotes.

MetaGenus has a command line of its own: [metagenus.md](metagenus.md).

## Commands

```powershell
.\tools\MetaPool-cli.cmd info                 # runtime, Kaiju builds, memory, databases
.\tools\MetaPool-cli.cmd databases            # databases: parts, proteins, memory for one part
.\tools\MetaPool-cli.cmd runs                 # recent analyses (also those started from the window)
```

Options of every command: `--runtime <folder>` (another installed runtime; by default the folder in the
environment variable `METAPOOL_RUNTIME`, else the newest `~/metapool-wsl-runtime-v*`) and `--json` (the answer as
JSON). `METAPOOL_RUNTIME` also sets the runtime of `metacleaner`. `runs --last N` shows the last N analyses
(default 20); `tools\MetaPool-cli.cmd --version` prints the version.

### Analysis

```powershell
.\tools\MetaPool-cli.cmd run --db nr_euk_2026_11_04 --mode mem `
    -1 "G:\my reads\sample1_R1.fastq.gz" -2 "G:\my reads\sample1_R2.fastq.gz" `
    --threads 15 --ram 220 --out G:\results --name sample1
```

- `--db` — a database name from `databases`; `--mode mem` or `greedy` (default `mem`).
- `-1` / `-2` — reads (FASTA/FASTQ, `.gz` too); `-2` only for pairs.
- `--out` — the folder where `MetaPool_<name>` appears with the same contents the window saves:
  `krona.html`, `report/`, `kaiju/`, `raw/`.
- `--threads` (default: every thread but one), `--ram` — the Kaiju limit in GiB (default: 90 % of the
  Linux memory).
- The command picks the Kaiju build and the execution order itself, as the window does: a database of
  one part — plain Kaiju; of several — MEM or Greedy over all parts.
- Kaiju settings: `--min-length` 11 (both modes), `--min-score` 65, `--mismatches` 3, `--evalue` 0.01 (Greedy),
  `--no-seg`.

**Several samples in one job** (the database parts load once for all of them, which is faster): repeat
`-1` (and `-2`) or give a table:

```powershell
.\tools\MetaPool-cli.cmd run --db nr_euk_2026_11_04 --samples G:\samples.tsv --ram 220 --out G:\results --name batch1
```

`samples.tsv` — one line per sample, tab-separated: `label<TAB>R1[<TAB>R2]`; paths may be relative to
the table itself. Up to 64 samples; all single-end or all paired.

### Trim the reads before an analysis

```powershell
.\tools\MetaPool-cli.cmd trim --samples G:\samples.tsv --out G:\trimmed
```

Cuts the adapters and the poor tails off the reads of every sample with fastp and writes the trimmed files into the new folder `--out`; the samples' own
files are only read. `-1`, `-2` and `--samples` are those of `run`. Settings: `--adapters` (`auto`, `truseq`, `nextera`, `mgi`, `none` or letters),
`--tail-quality` 20, `--shortest` 33, `--poly-g` (`auto`, `yes`, `no`). When it is worth it, and what it cuts exactly: [trimming.md](trimming.md).

### Resume a stopped analysis

```powershell
.\tools\MetaPool-cli.cmd resume 20261115-194933-a7ce0ac99f18 --out G:\results --name sample1
```

When a job stops (Ctrl+C, «Stop» in the window, a PC shutdown, an error), its finished parts are kept:
`resume` continues where it stopped — the same reads, database and settings; finished parts are not
searched again (their files are checked by their checksums). The run ID is printed at the start and
after a stop, and `runs` lists it. If the job is running in the window right now, `resume` refuses
(exit code `2`).

### Save the results folder of a finished analysis again

```powershell
.\tools\MetaPool-cli.cmd export 20261115-194933-a7ce0ac99f18 --out G:\copies --name sample1
```

Writes the same `MetaPool_<name>` folder that `run --out` wrote, from the result kept in Linux: for an analysis
started in the window, for a folder that was deleted or for a second copy elsewhere. Before anything is copied, every
file of the result is checked against the analysis's completion certificate (place, size, SHA-256), and every copy
against its source. Nothing is searched: the database and the reads are not needed. An existing folder is never
replaced (a second export gives `MetaPool_<name>_2`).

Refused with exit code `2` and no folder: an analysis that did not finish (continue it with `resume`), an unknown run,
a result whose files changed since the analysis, an analysis the window is running right now, an unusable `--name`.

### Compare with another Kaiju output

```powershell
.\tools\MetaPool-cli.cmd compare --run 20261115-194933-a7ce0ac99f18 --kaiju-out G:\kaiju\sample1.out
```

Compares every read (status, taxon, length/score) and the rank tables. The run ID comes from `runs` or
from the `run …` line at the start. For a batch add `--sample N`. `--save file.json` saves the report.
The original reads are not needed for the comparison.

## For scripts

- Progress goes to stderr, the answer to stdout; with `--json` stdout holds JSON only.
- Exit codes: `0` — done; `1` — an error during the work; `2` — refused before it started (no database
  or file, a RAM limit below one database part); `3` — `compare` found differences; `130` — stopped.
- **Ctrl+C** stops the job like «Stop» in the window; continue with `resume`. So do `kill` (SIGTERM) and a closed
  terminal or SSH session (SIGHUP): the running Kaiju ends too, nothing is left behind. After a `kill -9` or a lost Linux the next
  `resume` first ends what that job left running.

A loop over samples in PowerShell:

```powershell
Get-ChildItem G:\reads\*_R1_001.fastq.gz | ForEach-Object {
    $r2 = $_.FullName -replace '_R1_', '_R2_'
    .\tools\MetaPool-cli.cmd run --db nr_euk_2026_11_04 -1 $_.FullName -2 $r2 --ram 220 --out G:\results --name $_.BaseName --quiet
    if ($LASTEXITCODE -ne 0) { Write-Host "FAILED: $($_.Name)" }
}
```

(With many samples and a database of several large parts, one batch with `--samples` is faster than a
loop: the parts load once.)

## Verified / not verified

- **Verified:**
  - on Linux: MEM and Greedy, single-end and paired reads on the
    viruses database — as plain Kaiju on the same index, 0 differences; a batch of two samples = two
    separate runs; a 3-part database = the one-part one; `compare` (equal — code 0, one changed taxon —
    code 3); six kinds of refusal — code 2 and no job started; a `C:\…` path; Ctrl+C — code 130, the job
    recorded as stopped;
  - on Windows: `MetaPool-cli.cmd` with files from a folder with
    a space and Cyrillic in its name against the window's client — 8 jobs, classification and Kaiju
    files byte for byte, rank tables equal;
  - `export`: MEM and Greedy over three parts: the exported folder equals the one `run` saved, 32 files
    byte for byte; an older analysis: 31 files equal their certificate; a cancelled or unknown analysis, a bad name
    and a changed result file: exit 2, no folder.
- **Not verified:** large databases and real samples through the command.
