# MetaPool on Linux

MetaPool also runs on a computer or server that runs Linux itself: no Windows, no WSL, no administrator rights,
no internet for the installation. It is the same program: the same windows, command line, Kaiju builds and files, so a
job gives the same answer as on Windows.

## What it needs

| | |
|---|---|
| Processor | 64-bit Intel or AMD (x86_64). ARM is not supported. |
| Memory | as on Windows, for one part of the database ([requirements](requirements.md)); all of the computer's memory can be used, nothing is kept for Windows |
| Disk | 3 GB for MetaPool, and the database: tens to hundreds of GB, on a Linux file system (ext4, xfs, btrfs), not exFAT or NTFS |
| For the window | Python 3.10 or newer with Tk from your system: `sudo apt install python3-tk` on Ubuntu, `sudo dnf install python3-tkinter` on Fedora. The command line needs neither |
| For the Krona charts, and for fungi in MetaGenus | perl with its usual modules, which nearly every Linux has; without it everything but the charts and ITSx works |

The search programs and the worker's Python bring their own libraries, the C library included, so they do not depend on
the version of your Linux.

## Installing

1. Unpack `MetaPool-<version>-linux-x86_64.tar.gz` into a folder and keep it: the window runs from there.
2. In that folder, choosing a disk with room for the databases:

   ```bash
   ./install.sh --location /data/metapool
   ```

   Without `--location` the data goes to `~/metapool-data`. The data folder must be new or empty; it is made for your account
   alone. Its path must have no colon, comma, tab or line break, which Linux's own search paths and Kaiju's lists of files cannot
   hold; spaces are fine. The same goes for the folder the archive is unpacked in. The installer checks every file of the release against `SHA256SUMS`, unpacks the pinned programs, installs the worker
   and starts it once. It takes less than a minute.
3. `./MetaPool` opens the window, `./MetaCleaner` opens MetaCleaner, `./MetaGenus` opens [MetaGenus](metagenus.md). To try it:
   «Database & runtime» → «Install tiny example».

Over SSH use the command line, or `ssh -X` for the window.

## The command line

`tools/metapool` and `tools/metacleaner` take the same commands and options as on Windows ([cli.md](cli.md)):

```bash
tools/metapool databases
tools/metapool run --db viruses_refseq_237 --mode mem -1 R1.fq.gz -2 R2.fq.gz --ram 16 --out results
tools/metapool resume RUN_ID --out results
```

`tools/metagenus` is MetaGenus's command line ([metagenus.md](metagenus.md)).
`tools/build-nr_euk` and `tools/build-viruses` build the databases ([nr_euk](nr_euk_build.md), [viruses](viruses_build.md)); run
one again after an interruption and it goes on.

A long analysis should outlive your SSH session: start it in `tmux` or `screen`.

## Updating

Close the windows and commands of the old version, unpack the new one into a new folder, and run there

```bash
./install.sh --update --location /data/metapool
```

The databases, MetaCleaner's host databases and MetaGenus's references move to the new version; nothing is copied. If the new
version does not start, they go back. Finished results you saved stay where they are. Jobs that did not finish cannot be resumed by the new version, so
the installer names them and asks first.

## Removing

Delete the program folder and the data folder. Nothing else was written, except the results you saved.

## A database from Windows

A database folder is the same on both systems. Copy the whole folder with its name from
`metapool-wsl-runtime-v<N>/databases/` of the old computer into the same folder of the new one, then open MetaPool. It
checks every file against the database's own hashes before the first search.

## What has been checked, and what has not

Checked inside MetaPool's Ubuntu 24.04 with WSL hidden from it (no Windows drives, none of its variables): the installation, its
refusals, updates and a failed update, also on a computer that says it has 4 GB of memory; MEM and Greedy, single reads and pairs, over
parts and on a whole index, read by read against plain Kaiju; stop and resume; turns; the command line; MetaCleaner; MetaGenus on
published reads, against its commands run by hand; the builder of nr_euk on a small database; the windows.

All of it, but MetaCleaner's window, passed once more with every library of the system refused to MetaPool's programs, as if they were too old for them. None was asked
for: the programs bring all they need. (The window itself is drawn by your system's Python.)

Not checked yet: a computer without Windows, another distribution than Ubuntu 24.04, a large database, the look of the windows with a
Linux system's own fonts. If something there does not work, it is most likely the window; please report it with
`work/install-*/summary.json` or the message.
