# MetaPool: installing on a new PC

This is about Windows; for Linux itself see [linux.md](linux.md).

The release is one ZIP (`MetaPool-<version>.zip`, ~465 MB) that installs without the internet.

## What the PC needs

- Windows 10/11 x64.
- **WSL 2.** The MetaPool installer neither installs nor updates WSL. If it is missing: PowerShell as
  administrator → `wsl --install --no-distribution` → restart.
- A large drive for the Linux disk: it holds every database (hundreds of GB) and never shrinks.

## Steps

1. Extract the whole ZIP to a short path, for example `C:\MetaPool`.
2. Run once, in that folder: `Install-MetaPool.cmd --location E:\MetaPool\wsl` (a folder on a large drive;
   the installer refuses the system drive unless you pass a folder on C: explicitly). About 5 minutes,
   offline:
   1. checks that WSL is present;
   2. checks the SHA-256 of the Ubuntu image and of the Linux packages;
   3. creates the **separate** WSL system `MetaPool-Ubuntu-24.04` at `--location` from the bundled
      official Ubuntu 24.04.5 image;
   4. as root, creates the ordinary account `metapool` (no password) and unpacks the pinned packages:
      Kaiju upstream, the MEM v2 and Greedy builds, `mpmem`, `mpgreedy`, `mppack`, the Kaiju helper
      tools, KronaTools, fastp (for «Trim…»), Bowtie2 (for MetaCleaner), VSEARCH, cutadapt and ITSx (for
      MetaGenus);
   5. as `metapool`, installs the runtime `~/metapool-wsl-runtime-v<n>` with the fingerprints of *this*
      PC, checks it and selects it for the MetaPool folder.

   Existing WSL systems, accounts and runtimes are not changed: if `MetaPool-Ubuntu-24.04` already
   exists, the installer stops. The installation logs are in `work\install-<time>\`.
3. Open `MetaPool.exe`. To try it: «Database & runtime» → «Install tiny example». `MetaCleaner.exe` opens
   host removal, `MetaGenus.exe` the analysis of amplicon reads: 16S, ITS, 18S ([metagenus.md](metagenus.md)).

None of the programs is signed, so Windows may warn at the first start («Windows protected your PC»): «More info» → «Run
anyway». If the PC does not let them start at all (a company's rule, an antivirus program), `tools\MetaPool.cmd`,
`tools\MetaCleaner.cmd` and `tools\MetaGenus.cmd` do the same. The other files of `tools\` are listed in its `README.txt`.

If something goes wrong on a PC and someone is to look at it, `tools\Collect-MetaPool-logs.cmd` gathers what is needed into one
zip beside `MetaPool.exe`: the jobs' logs from Linux, the state of the Linux disk, the Windows events about stops and
updates. It changes nothing and needs no administrator rights. Paths and the names of files and samples are in it; reads are not.

A newer MetaPool later: extract its ZIP into a new folder and run `Install-MetaPool.cmd --update` there;
the databases move into the new runtime and finished jobs are kept. The Linux disk can also move between
PCs on an SSD: [portable_disk.md](portable_disk.md).

## Why a runtime cannot simply be copied

A runtime pins the WSL kernel, `/etc/os-release` and the Python of the PC where it was installed, and
refuses to start on another PC. This guards against an unnoticed change of the environment. So only the
self-contained Kaiju and tool packages (their own loader and libraries) travel; the runtime itself is
installed again.

## The offline part (`linux/`)

| File | Pinned by |
|---|---|
| `ubuntu-24.04.5-wsl-amd64.wsl` (388 975 696 bytes) | SHA-256 `bb415d82…6039e` — the same as in Microsoft's WSL list (`ubuntu-lock.json`) |
| `metapool-linux-packages-v<n>.tar` | its SHA-256 and the SHA-256 of every package manifest (`linux-packages-lock.json`) |

`scripts/build_linux_bundle.py` builds the packages from this PC's store (read-only). The release is
built by `scripts/build_windows_portable.py … --installer`.

## Verified

Rehearsals on the development laptop: the ZIP extracted into a new empty folder, the installer
creating a separate test system (`--distribution MetaPool-Test-Ubuntu-24.04`; the working system
untouched), and the update of an installed version (`tests/packaging/update_rehearsal.sh`).

**Not verified:** a really different PC (another WSL kernel, a PC without WSL) run by someone else; a
large database right after a fresh installation.
