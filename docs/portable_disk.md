# The MetaPool portable disk

All of MetaPool's Linux — runtimes, Kaiju packages, databases, jobs — lives in one file, `ext4.vhdx` (the
WSL Linux disk). If it is on an external SSD, the SSD can move to another Windows PC and you work there:
the file is registered where it lies; nothing is copied or rebuilt.

## What the other PC needs

- Windows 10/11 with WSL 2 (`wsl --version` must print a version). Without WSL: PowerShell as
  administrator → `wsl --install --no-distribution` → restart.
- Nothing else: Python, MetaPool and Linux are on the SSD.

## How to lay out the SSD

Side by side on the SSD:

```
G:\MetaPool\wsl\ext4.vhdx          ← the Linux disk (as Install-MetaPool.cmd --location G:\MetaPool\wsl installs it)
G:\MetaPool-<version>\              ← the MetaPool folder (the extracted ZIP)
```

An SSD is already laid out this way if MetaPool was installed with `--location <SSD>:\MetaPool\wsl`.

## Leaving a PC

1. Close every MetaPool window (and the MetaPool command line). While a database build runs
   (`Build-nr_euk.cmd`, `Build-viruses.cmd` in `tools\`), detaching refuses: wait until it ends.
2. Double-click `tools\Detach-MetaPool-Disk.cmd` in the MetaPool folder (or `Install-MetaPool.cmd --detach`).
3. If other WSL systems run on the PC, Windows holds the disk until they stop: the installer names them
   and asks for `YES` to run `wsl --shutdown` (this stops all of the PC's Linux, not only MetaPool).
4. Wait for `Done: the disk is free` and eject the SSD with «Safely Remove Hardware».

## Arriving at another PC

1. Plug in the SSD.
2. Double-click `tools\Attach-MetaPool-Disk.cmd` in the MetaPool folder on the SSD (or
   `Install-MetaPool.cmd --attach`). The disk is looked for in `<SSD letter>:\MetaPool\wsl`; another
   path: `Install-MetaPool.cmd --attach E:\somewhere\ext4.vhdx`. Not «Run as administrator»: started so, it refuses,
   since the disk must open for you as MetaPool's window opens it, without those rights; when they are
   needed, it asks Windows itself.
3. At the end: `Done. Databases: … Open MetaPool.exe.` Open `MetaPool.exe`.

The installer shows how much memory MetaPool's Linux sees. By default WSL takes half of the PC's memory;
one part of nr_euk 2026 needs ~112 GiB. If that is too little, it suggests the lines for
`%USERPROFILE%\.wslconfig` (`[wsl2]`, `memory=…GB`), then `wsl --shutdown` and MetaPool again. If `.wslconfig` gives
Linux so much that Windows keeps less than 16 GiB (or 15 % of a small PC's memory), it warns and suggests the same line:
during a long build Windows could run out of memory and stop Linux with it.

## Special cases

- **The same PC, the same SSD letter:** nothing to do — open `MetaPool.exe` (or `--attach`, which answers
  `Already registered`).
- **The same PC, another SSD letter:** `--attach` says the old folder is gone — run
  `Install-MetaPool.cmd --attach --replace-missing`. Only the registration whose file disappeared is
  removed; no data is touched.
- **The PC already has its own MetaPool system** (the name `MetaPool-Ubuntu-24.04` is taken):
  `Install-MetaPool.cmd --attach --distribution MetaPool-SSD`. A MetaPool runtime remembers its system
  name, so this folder's runtime is installed for the new name and the databases move into it (a rename
  on the same disk, no copying). The installer asks for `YES`.
- **Back at the PC where the disk has its old name** (and on the other PC a runtime was installed under
  another name): attaching takes the old runtime and moves the databases back into it;
  otherwise it would open without databases.
- **The MetaPool folder is newer than the runtime on the disk:** the same — it asks for `YES` and installs
  the new version on the disk, like `--update`; the databases, and MetaCleaner's host databases, move into it. Unfinished
  jobs cannot be resumed afterwards: the installer names them and asks first, also when the disk only changes its name.
- **Another PC with another Windows user** (almost always the case, even when the names look alike):
  WSL leaves `ext4.vhdx` to the Windows user who made it and to the Administrators group, so Windows refuses
  the file to the user of the other PC, and WSL cannot open the disk. `--attach` checks this first and says
  so. After `YES`, Windows asks for administrator rights: its window names icacls (Microsoft Windows), the
  program that adds the access; answer «Yes». This PC's user is then in the file's access list with full
  access, the same as the first user has. Nothing else changes: the first PC's user keeps its access, the
  owner stays, the data are not touched.
  - Without `YES`, or when the Windows prompt is declined, the disk stays as it was.
  - Without administrator rights on this PC, an administrator can paste the command the installer prints into
    PowerShell (`& '<Windows>\System32\icacls.exe' '<disk>\ext4.vhdx' '/grant' '*<SID of this user>:F'`).
  - `--yes` also answers this question; the Windows prompt still appears.
  - Back on the first PC nothing is needed: its user's entry and the owner were not touched.

## Never

- **Never run `wsl --unregister MetaPool-Ubuntu-24.04`** (or the disk's other name) while the SSD is
  attached: that command **deletes the file `ext4.vhdx` with every database**. To leave a PC,
  `Detach-MetaPool-Disk.cmd` is enough; a registration without its disk on another PC harms nothing.
- Do not unplug the SSD while MetaPool works or before `--detach` said `Done`.
- One `ext4.vhdx` cannot be open on two PCs at once; a copy of the file is a separate system (its jobs
  and databases live on separately).
