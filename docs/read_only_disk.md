# When MetaPool's Linux disk turns read-only

MetaPool stops with:

```
MetaPool's Linux file system has become read-only, so nothing can be written and the
analysis cannot run.
```

or with the raw error behind it:

```
OSError: [Errno 30] Read-only file system: '/home/metapool/metapool-wsl-runtime-vN/work/.../owner.json'
```

**This is not a MetaPool fault and MetaPool cannot repair it.** Linux mounts an ext4 volume with
`errors=remount-ro`: the moment the kernel finds the file system inconsistent, it makes the whole volume
read-only so that the damage cannot spread. Everything after that fails to write, including the record
of the failure itself.

**Your databases and finished analyses are not changed by this.** A read-only mount cannot alter them, and
the unfinished analysis wrote nothing worth keeping.

## 1. Find out what happened, before changing anything

With MetaPool's windows closed:

```powershell
wsl -d MetaPool-Ubuntu-24.04 -u root -- dmesg
```

Look for lines naming `EXT4-fs error`, `I/O error`, `Remounting filesystem read-only`, or the device.
Keep that output — it says whether this was file-system damage, a failing disk, or the host running out
of space while the virtual disk grew. Also check free space on the Windows drive that holds the disk file,
and the drive's health:

```powershell
Get-Volume | Where-Object DriveLetter | Select-Object DriveLetter, FileSystemLabel, SizeRemaining, Size
```

```powershell
Get-PhysicalDisk | Select-Object FriendlyName, HealthStatus, OperationalStatus
```

## 2. Shut the system down cleanly

```powershell
wsl --shutdown
```

Wait for it to return before going on. **Never run `wsl --unregister` on the MetaPool system: that deletes
the disk with every database on it.**

## 3. Check and repair the file system

The root file system cannot be repaired while it is mounted, so the disk file is attached as a plain block
device and checked from outside. Needs WSL 2.0 or newer and an administrator PowerShell. The path is the
`--location` folder that `Install-MetaPool.cmd` was given, plus `ext4.vhdx` — on a portable disk that is
`<drive>:\MetaPool\wsl\ext4.vhdx`, and the `compact-ext4-vhdx.txt` beside it names the same file. Use your
own path in place of the example:

```powershell
wsl --mount --vhd "G:\MetaPool\wsl\ext4.vhdx" --bare
```

Then, in any other WSL distribution (`Ubuntu-24.04` of the Microsoft Store will do):

```powershell
wsl -d Ubuntu-24.04 -u root -- lsblk
```

Find the disk that has just appeared — it is the one whose size matches the file and which has no mount
point — and check it, where `sdX` is that device:

```powershell
wsl -d Ubuntu-24.04 -u root -- e2fsck -f -y /dev/sdX
```

`e2fsck` prints what it repaired. Then detach it:

```powershell
wsl --unmount "G:\MetaPool\wsl\ext4.vhdx"
```

Open MetaPool again. If `e2fsck` found and fixed errors, run one small analysis on a tiny database before
starting a long one.

## 4. If it comes back

A file system that goes read-only again after a clean `e2fsck` usually means the hardware, not the file
system. Check the drive's SMART data, copy the databases off it, and rebuild on another disk. MetaPool's
databases are ordinary folders: they can be copied, and `Install-MetaPool.cmd` registers them again on the
new disk.

## How to avoid it

- **Compact the disk only after `wsl --shutdown` has returned**, never while MetaPool or any WSL window is
  open. `diskpart`'s `compact vdisk` on a disk that is still in use is the most common way to damage it.
- **Keep free space on the Windows drive that holds `ext4.vhdx`.** This is the most common cause. The file
  grows whenever the guest writes — a long analysis writes a great deal, since every finished chunk is kept
  so the job can be resumed — and a host drive that fills while it grows gives the guest I/O errors, which
  is exactly what turns the volume read-only. Watch the Windows drive, not only `df` inside Linux.
- **The virtual disk never shrinks by itself.** Deleting files inside Linux does not give Windows the space
  back: the file keeps its size until it is compacted, with MetaPool closed and `wsl --shutdown` returned,
  from the window (below), or by `diskpart /s <the folder>\compact-ext4-vhdx.txt` as administrator. So
  after clearing out old analyses, compact — otherwise the host drive stays as full as it was.
- Stop analyses with «Stop» in the window rather than closing the window or shutting the PC down: a
  stopped job keeps its finished parts and the file system is left consistent.

## What MetaPool does about it

- Before each part and each chunk, the worker checks that its workspace is writable, and refuses the job
  with the message above instead of failing halfway through. A refused job has changed nothing.
- A write that still fails with `EROFS` in the middle of a job is reported with the same message, not as a
  bare `OSError`, because on a read-only file system the record of the failure cannot be written either —
  the raised error is all the window can show.

## Keeping the disk from filling

Inside WSL, `df` and every program that asks Linux for free space are told the room of the *virtual* disk —
1 TB by default — not what the Windows drive under `ext4.vhdx` still has (on one PC Linux said 935 GiB free
while the drive had 99 GiB). So MetaPool asks both:

- **What can be written** is the smaller of Linux's own free space and the free space of the Windows drive
  holding `ext4.vhdx`. MetaPool finds that file the way `wsl` does, from the system's `BasePath` in the
  Windows registry (read with `reg.exe` once per worker); `METAPOOL_LINUX_DISK=/mnt/<drive>/<folder>/ext4.vhdx`
  names it directly. When it cannot be found the window says so, and only Linux's own number is watched.
  Space freed inside Linux is not counted until the disk is compacted: ext4 may well put new data on blocks
  the file never had.
- **A job is not started**, and a stage does not begin, with less than **4 GiB** to spare (`FLOOR` in
  `src/metapool/platform/disk.py`) on top of what it needs to start.
- **While a job runs, a guard looks every half second.** Below 4 GiB it stops the job as «Stop» does and the
  window says why («The disk is nearly full: only … GiB can still be written on drive G: …»). Nothing done is
  lost: free space (on that drive, or by compacting the Linux disk), then «Resume».
- **Greedy by levels runs in groups as large as the disk allows**: «Greedy by levels: from read … of …, in
  groups of up to … reads (about … to go); a group needs about … GiB of disk, … GiB can be written». Each group
  is searched, published and deleted before the next begins, so ten samples need the room of one group, not of
  all of them; more groups only take longer (every part is loaded once per pass per group). For planning a group
  MetaPool also counts the blocks the Linux disk's file already holds and Linux no longer uses — the next group
  writes over them without the file growing — but the guard above does not, so after a long run that grew
  `ext4.vhdx`, compacting it (with MetaPool closed) gives the Windows drive its space back. A job that cannot hold
  even 100,000 reads at a time is refused before it writes; a group the guard had to stop is planned half as
  large on «Resume». On the medium test database a group needs 19 KB per read pair of 2x250, measured; on nr_euk 2026 a read
  costs more — how much is measured by the first group of the first job. That group is sized by what a read is
  expected to take, and it is cut in place if the disk would not hold the rest. See [greedy_levels_design.md](greedy_levels_design.md) («Groups»,
  «Compact B rows») for what a read costs.

## Freeing the disk from the window

«Jobs» → «Debug…» lists what analyses keep on the Linux disk and deletes what is chosen ([gui.md](gui.md)). An
update makes a new runtime and leaves the analyses of the old one where they were (they can fill the drive under
`ext4.vhdx`), so after an update look first at «Older MetaPool versions».

Deleting frees space inside Linux at once; the Windows drive sees it only after the disk is compacted.
«Compact the Linux disk…» does what the steps above do by hand:

1. MetaPool lets go of Linux and runs `wsl --shutdown`, then waits (up to two minutes) until no process holds
   `ext4.vhdx` — a WSL terminal, Docker or MetaCleaner would; if one still does, nothing is compacted. One
   compaction runs at a time: a second MetaPool window that asks meanwhile is told to wait.
2. MetaPool asks Windows itself to compact the file (`CompactVirtualDisk` of `virtdisk.dll`): no
   administrator rights, the disk is not attached, and Windows' own reason is shown when it refuses. A large disk takes
   up to an hour. If something starts WSL again just before, WSL is stopped again, three times at most.
3. Only when Windows refuses this account, it asks for administrator rights and diskpart runs `select vdisk`,
   `attach vdisk readonly`, `compact vdisk` and `detach vdisk`. The scripts are written anew into a
   folder of their own under `work\compact` and removed afterwards; `cmd.exe`, `diskpart.exe` and `PING.EXE` are called
   by their full paths in Windows' System32 folder, and `cmd /d` skips any AutoRun command of the elevated account.
   When it fails, the script waits 15 seconds and runs `detach vdisk` again; MetaPool then waits up to a minute for
   Windows to let go of the file. If it still holds it, the window says so: the disk may still be attached — detach
   it in Disk Management (Action, Detach VHD) or restart Windows before MetaPool connects to Linux.
4. The window says the file's size before and after and the drive's free space, and connects to Linux again. Every
   attempt, a failed one too, leaves a line in `work\compact\compact.log` of the MetaPool folder.

What compaction gives back is what Linux has deleted: WSL mounts its disk with `discard`, so the blocks of deleted files are released in `ext4.vhdx`. Windows takes the disk's path as it is; only
diskpart needs help: a path with letters it cannot read from a script (Cyrillic, for example) is given to it by its short 8.3 name, or else through a junction with a
Latin name in the folder MetaPool of `%ProgramData%`, removed afterwards.
