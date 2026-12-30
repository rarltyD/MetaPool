# The portable Windows folder

MetaPool for Windows is one folder (and its ZIP) with its own pinned Python 3.12 x64, standard library and Tcl/Tk.
No system Python is needed. Kaiju does not run in this folder: it runs in the separate WSL system
`MetaPool-Ubuntu-24.04`, which the release folder can install offline.

## Two kinds of folder

- **The release folder** (built with `--installer`): `Install-MetaPool.cmd`, `Attach-MetaPool-Disk.cmd` and
  `Detach-MetaPool-Disk.cmd` in `tools\`, the pinned Ubuntu image and Linux packages in `linux/`, and the installer scripts.
  `START_HERE.txt` gives the steps; the full guide is [new_pc_install.md](new_pc_install.md).
- **A folder without the installer**: for a PC that already has the MetaPool Linux system. It does not install
  WSL, the Linux worker or databases.

## For the user

1. Extract the **whole** folder to a short, writable path (for example `C:\MetaPool`). Do not run anything from
   inside the ZIP and do not move single files out of the folder. `cmd.exe` refuses `.cmd` files on very long
   paths, so keep the folder path short.
2. Release folder on a new PC: run `Install-MetaPool.cmd --location <large disk>\MetaPool\wsl` once; later releases:
   `Install-MetaPool.cmd --update`.
3. Open `MetaPool.exe` (the window), `MetaCleaner.exe` (host read removal) or `MetaGenus.exe` ([bacteria by the 16S gene](metagenus.md)).
   `MetaPool-cli.cmd`, `MetaCleaner-cli.cmd` and `MetaGenus-cli.cmd` in `tools\` are the command lines ([cli.md](cli.md)).
4. To try it: Database & runtime → Install tiny example. The examples are artificial sequences for checking, not a
   biological reference.

The window keeps its logs and the copies of results inside its folder. The history of jobs belongs to the pinned
Linux runtime that ran them; choosing another runtime keeps the previous one, and an old job never continues with
another engine or input.

## How the folder protects itself

- `portable-manifest.json` lists the Python, Tk, SQLite and OpenSSL versions, the application version and the
  SHA-256 and size of every file.
- `MetaPool.exe`, `MetaCleaner.exe` and `MetaGenus.exe` only start the folder's own `pythonw.exe`. Their source is
  `native/launcher/launcher.cs`; `scripts/windows_launchers.py` compiles it with the C# compiler of Windows, the same bytes each
  time. They are not signed. `tools\MetaPool.cmd`, `tools\MetaCleaner.cmd` and `tools\MetaGenus.cmd` do the same where the PC does not
  let them start; the folder check lets the three programs be absent, but not changed.
- At each start `scripts/portable_bootstrap.py` (with `-I -B`, so no site modules, user paths or bytecode) looks at every pinned
  file and that `src/` and `runtime/` contain no extra modules or DLLs, then starts the unchanged `MetaPool.pyw`,
  `MetaCleaner.pyw` or `MetaGenus.pyw`. The first start reads every file and compares its SHA-256; so does one start a week. In between
  the files of the folder itself (the programs) are read each time, and any other that still has the size and the dates it had then
  (`work/folder-check.json`) is not read again, so the window opens at once. The Linux image and packages are nine tenths of the folder and are used by the installer only: a start sees that
  they are there and as large as they should be. A changed or incomplete folder stops with a message to extract the ZIP again.
  The installer launchers read all of the folder each time before installing anything into Linux.
- `wsl-worker.json` and `wsl-workers/` may change when a runtime is chosen; their first SHA-256 stays in the manifest,
  and the worker's own pins are checked by the adapter.
- To check a folder by hand:

  ```powershell
  & '<folder>\runtime\python\python.exe' -I -B '<folder>\scripts\portable_bootstrap.py' --initial
  ```

  The SHA-256 shows integrity against the local manifest only. The folder is not code-signed; this is not a check of
  the publisher's identity.

## Building it (developer)

`scripts/build_windows_portable.py` takes a fresh destination, the official package of CPython for Windows x64
([python-3.12.10-amd64.zip](https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.zip), as downloaded; its
SHA-256 is pinned in `vendor/python-3.12.10-windows.lock.json`, and no other is taken) and optionally a worker config.
It never replaces an existing folder or ZIP. Run it with any Python 3.12 for Windows:

```powershell
python -I -B scripts/build_windows_portable.py --destination '<folder>\MetaPool-<v>' `
  --python-package '<folder>\python-3.12.10-amd64.zip' `
  --installer --archive '<folder>\MetaPool-<v>.zip' --output '<new folder for the record>'
```

The version comes from `pyproject.toml`; the builder does not raise it.

What goes in: every Python file of `src/`, `MetaPool.pyw`, `MetaCleaner.pyw`, `MetaGenus.pyw`, `pyproject.toml`, `source-lock.json`,
`LICENSE`, `README.md`, the user guides in `docs/`, the database scripts (`build_nr_euk.py`, `build_viruses.py`,
`nr_euk_from_fmi.py`, `import_kaiju_index.py`, `convert_database.py`, `check_last_letter.py`) with their `.cmd`
launchers, the command lines, the Bowtie2 builder and its pin, and small examples. What stays out: jobs, databases,
engines, `vendor/` (except two Kaiju lists), evidence, third-party `site-packages`, Python installer tools, Tcl
demos and CPython test modules.

Before the folder is published each source file is checked again against its first SHA-256; a change during copying
fails the build and keeps the staging folder for inspection. Links, junctions and unsafe relative paths are refused.
The ZIP is written from the unchanged set and read back.

## Licences

The folder keeps `runtime/python/LICENSE.txt` and the notices in `licenses/`: Python's own text (PSF and earlier
licences, the Microsoft Distributable Code terms, bzip2, libffi, OpenSSL, Tcl/Tk), the page of its documentation with the
notices of what is compiled into it (Expat, zlib, mpdecimal and others) and Tk's. MetaPool itself is
GPL-3.0-or-later (`LICENSE`); Kaiju's GPL sources travel with the Linux packages. The build smoke test imports the
standard library, SQLite, SSL and ctypes, creates a Tk window and lists the loaded DLLs: every DLL must come from the
runtime or the Windows system folder (the one exception checked by path and Microsoft signature is Windows
Defender's `MpOav.dll`). [third_party.md](third_party.md) names every program and library that others made, with the source of
its exact version; it travels with the folder, and a build is refused when the Python in it has other versions than that page says.
