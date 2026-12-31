"""Build a fresh, pinned Windows GUI folder with the official CPython/Tk of python.org.

No downloads, installer, PATH/registry changes, copying old jobs or replacing
old bundles. WSL and Kaiju are separately installed, selected external engines.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid
import zipfile


def shown_version(version: str) -> str:
    """1.3.0b1 -> 1.3.0-beta, as the window shows it (metapool.display_version; this script
    may run with any Python, so the package is loaded from this checkout's src/)."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    try:
        from metapool import display_version
    finally:
        sys.path.pop(0)
    return display_version(version)


def kaiju_source() -> str:
    """vendor/kaiju-<version> (metapool.kaiju_pins), loaded from this checkout's src/ as above."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    try:
        from metapool.kaiju_pins import SOURCE
    finally:
        sys.path.pop(0)
    return SOURCE


def windows_launchers():
    """scripts/windows_launchers.py of this checkout (this file may itself be loaded by its path)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import windows_launchers as module
    finally:
        sys.path.pop(0)
    return module


ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = "metapool-windows-portable-v1"
EXCLUDED_LIB = {"__pycache__", "site-packages", "ensurepip", "idlelib", "turtledemo", "test", "tests"}
ROOT_RUNTIME = ("python.exe", "pythonw.exe", "python3.dll", "python312.dll", "vcruntime140.dll", "vcruntime140_1.dll", "LICENSE.txt")
TCL_DIRECTORIES = ("tcl8", "tcl8.6", "tk8.6")
PYTHON_PIN = ROOT / "vendor/python-3.12.10-windows.lock.json"
LICENSE_PAGE = "Doc/html/license.html"      # the notices of everything compiled into Python: Expat, zlib, mpdecimal, …


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def safe_relative(value):
    path = PurePosixPath(value)
    if (not value or "\\" in value or ":" in value or path.is_absolute()
            or any(part in {"", ".", ".."} for part in value.split("/"))
            or any(ord(char) < 32 for char in value)
            or any(part.endswith((".", " ")) or re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", part, re.IGNORECASE)
                   for part in value.split("/"))):
        raise ValueError("Unsafe package path: " + value)
    return path


def regular_file(path):
    path = Path(path)
    if path.is_symlink() or not stat.S_ISREG(path.stat(follow_symlinks=False).st_mode):
        raise ValueError("Package sources must be regular files without links: " + str(path))
    # Reject junction/reparse points as well as ordinary symlinks on Windows.
    for parent in (path, *path.parents):
        if getattr(parent.stat(follow_symlinks=False), "st_file_attributes", 0) & 0x400:
            raise ValueError("Package sources cannot traverse reparse points: " + str(parent))
    return path


def tree_files(root, *, excluded=(), suffix=None):
    root = Path(root)
    result = {}
    for folder, directories, names in os.walk(root, followlinks=False):
        directories[:] = sorted(name for name in directories if name not in excluded)
        for name in directories:
            candidate = Path(folder) / name
            if candidate.is_symlink() or getattr(candidate.stat(follow_symlinks=False), "st_file_attributes", 0) & 0x400:
                raise ValueError("Package directory cannot be a link: " + str(candidate))
        for name in sorted(names):
            if name.endswith((".pyc", ".pyo")) or (suffix is not None and not name.endswith(suffix)):
                continue
            path = regular_file(Path(folder) / name)
            relative = path.relative_to(root).as_posix()
            safe_relative(relative)
            result[relative] = path
    return result


def clean_environment(runtime):
    env = {name: value for name, value in os.environ.items()
           if not name.upper().startswith(("PYTHON", "TCL", "TK", "METAPOOL"))}
    env["PATH"] = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32")
    env["TCL_LIBRARY"] = str(Path(runtime) / "tcl/tcl8.6")
    env["TK_LIBRARY"] = str(Path(runtime) / "tcl/tk8.6")
    return env


PROBE = r'''
import ctypes, hashlib, json, os, pathlib, platform, sqlite3, ssl, sys, tkinter, zlib
root=pathlib.Path(sys.executable).resolve().parent
assert sys.version_info[:2] == (3,12)
assert platform.machine().lower() in {"amd64", "x86_64"}
assert hashlib.sha256(b"metapool").hexdigest() == "13fd87972cbb99c9b31ce71cfb4f83154fe6cd3cd1926a86b7c1689dcb3adf62"
assert zlib.decompress(zlib.compress(b"whole-reference")) == b"whole-reference"
db=sqlite3.connect(":memory:"); assert db.execute("select 2+3").fetchone() == (5,)
window=tkinter.Tk(); window.withdraw()
versions={"tcl":str(window.tk.call("info", "patchlevel")), "tk":str(window.tk.call("package", "require", "Tk"))}
libraries={name:str(window.tk.getvar(name)) for name in ("tcl_library", "tk_library")}
window.destroy()
from ctypes import wintypes
k=ctypes.WinDLL("kernel32",use_last_error=True); p=ctypes.WinDLL("psapi",use_last_error=True)
k.GetCurrentProcess.restype=wintypes.HANDLE
p.EnumProcessModules.argtypes=[wintypes.HANDLE,ctypes.POINTER(wintypes.HMODULE),wintypes.DWORD,ctypes.POINTER(wintypes.DWORD)]
p.GetModuleFileNameExW.argtypes=[wintypes.HANDLE,wintypes.HMODULE,wintypes.LPWSTR,wintypes.DWORD]
modules=(wintypes.HMODULE*1024)(); needed=wintypes.DWORD(); process=k.GetCurrentProcess()
assert p.EnumProcessModules(process,modules,ctypes.sizeof(modules),ctypes.byref(needed))
assert needed.value <= ctypes.sizeof(modules)
loaded=[]
for module in modules[:needed.value//ctypes.sizeof(wintypes.HMODULE)]:
    value=ctypes.create_unicode_buffer(32768); assert p.GetModuleFileNameExW(process,module,value,len(value))
    loaded.append(value.value)
print(json.dumps({"version":sys.version,"executable":sys.executable,"prefix":sys.prefix,"path":sys.path,
 "python_version":platform.python_version(),"architecture":platform.machine(),"sqlite":sqlite3.sqlite_version,
 "openssl":ssl.OPENSSL_VERSION,"tk_versions":versions,"tk_libraries":libraries,"loaded_modules":sorted(loaded),
 "isolated":sys.flags.isolated,"no_site":sys.flags.no_site,"dont_write_bytecode":sys.dont_write_bytecode}))
'''


def probe(runtime):
    runtime = Path(runtime).resolve(strict=True)
    result = subprocess.run([str(runtime / "python.exe"), "-I", "-B", "-c", PROBE],
                            env=clean_environment(runtime), cwd=runtime,
                            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    if result.returncode:
        raise RuntimeError("Windows Python/Tk runtime smoke failed: " + result.stderr[-12000:])
    value = json.loads(result.stdout)
    if value["architecture"].lower() not in {"amd64", "x86_64"} or not value["python_version"].startswith("3.12."):
        raise ValueError("This first portable build supports the inspected CPython 3.12 Windows x64 only")
    windows = Path(os.environ.get("SystemRoot", r"C:\Windows")).resolve()
    os_injected = []
    for name in value["loaded_modules"]:
        path = Path(name).resolve()
        if not (path.is_relative_to(runtime) or path.is_relative_to(windows)):
            defender = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Microsoft/Windows Defender/Platform"
            if path.name.lower() != "mpoav.dll" or not path.is_relative_to(defender.resolve()):
                raise ValueError("Runtime loaded a DLL outside its folder and Windows: " + name)
            # The inspected Windows Defender injects this OS protection module
            # outside C:/Windows. Preserve protection; require a real valid
            # Microsoft signature rather than a generic extra-DLL exemption.
            command = ("$ErrorActionPreference = 'Stop'; $notice = Get-AuthenticodeSignature -LiteralPath '" + str(path).replace("'", "''") + "'; "
                       "$result = @{status=$notice.Status.ToString(); subject=$notice.SignerCertificate.Subject}; "
                       "$result | ConvertTo-Json -Compress")
            encoded = base64.b64encode(command.encode("utf-16-le")).decode("ascii")
            signature_env = clean_environment(runtime)
            signature_env["PSModulePath"] = str(windows / "System32/WindowsPowerShell/v1.0/Modules")
            signature = subprocess.run([str(windows / "System32/WindowsPowerShell/v1.0/powershell.exe"),
                                        "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                                       timeout=15, env=signature_env)   # what it says of itself is in the system's
            try:
                signature = json.loads(signature.stdout)
            except json.JSONDecodeError as error:
                raise ValueError("Cannot read Defender signature check: stdout=" + repr(signature.stdout)
                                 + ", stderr=" + repr(signature.stderr)) from error
            if signature.get("status") != "Valid" or "Microsoft Corporation" not in signature.get("subject", ""):
                raise ValueError("Injected Defender module lacks a valid Microsoft signature")
            os_injected.append({"component": "Windows Defender MpOav.dll", "signature": signature})
    for name in (*value["path"], *value["tk_libraries"].values()):
        if not Path(name).resolve().is_relative_to(runtime):
            raise ValueError("Runtime library search escaped its folder: " + name)
    value["external_os_protection_modules"] = os_injected
    return value


def unpack_python(package, folder, pin=PYTHON_PIN):
    """What a release takes of the package of python.org, in a new folder. No other package is taken, not even one of the same version."""
    pin = json.loads(Path(pin).read_text(encoding="utf-8"))
    if sha256(package) != pin["sha256"]:
        raise ValueError(f"{package} is not the pinned {pin['file']} ({pin['url']}): its SHA-256 is another one")
    folder.mkdir()
    with zipfile.ZipFile(package) as archive:
        for entry in archive.infolist():
            name = entry.filename
            if not entry.is_dir() and ("/" not in name or name.startswith(("Lib/", "DLLs/", "tcl/")) or name == LICENSE_PAGE):
                safe_relative(name)
                archive.extract(entry, folder)
    return folder


def runtime_sources(runtime):
    runtime = Path(runtime).resolve(strict=True)
    sources = {"runtime/python/" + name: regular_file(runtime / name) for name in ROOT_RUNTIME}
    stdlib = tree_files(runtime / "Lib", excluded=EXCLUDED_LIB)
    for required in ("os.py", "encodings/__init__.py", "tkinter/__init__.py", "sqlite3/__init__.py"):
        if required not in stdlib:
            raise ValueError("Missing standard library file: " + required)
    sources.update({"runtime/python/Lib/" + name: source for name, source in stdlib.items()})
    for source in sorted((runtime / "DLLs").iterdir()):
        if source.name.startswith(("_test", "_ctypes_test")) or source.suffix.lower() not in {".dll", ".pyd"}:
            continue
        sources["runtime/python/DLLs/" + source.name] = regular_file(source)
    for directory in TCL_DIRECTORIES:
        sources.update({"runtime/python/tcl/" + directory + "/" + name: source
                        for name, source in tree_files(runtime / "tcl" / directory, excluded={"demos"}).items()})
    # Python's own two texts have between them the notice of each library it brings but SQLite and XZ Utils, which are in the public domain
    for name, source, notices in (("licenses/Python-LICENSE.txt", "LICENSE.txt", ("PYTHON SOFTWARE FOUNDATION LICENSE", "Microsoft Distributable Code",
                                                                                "Julian R Seward", "libffi - Copyright", "Apache License",
                                                                                "Regents of the University of")),
                                  ("licenses/Python-incorporated-software.html", LICENSE_PAGE, ("Thai Open Source Software Center", "Jean-loup Gailly",
                                                                                                "Stefan Krah")),
                                  ("licenses/Tcl-Tk-license.terms", "tcl/tk8.6/license.terms", ("Regents of the University of",))):
        sources[name] = regular_file(runtime / source)
        text = sources[name].read_text(encoding="utf-8")
        missing = [notice for notice in notices if notice not in text]
        if missing:
            raise ValueError(f"{source} of this Python lacks a notice that has to travel with it: " + ", ".join(missing))
    return sources


INSTALLER_SCRIPTS = ("install_new_pc.py", "install_new_pc_linux.py", "install_wsl_worker.py", "bundle_linux_python.py",
                     "move_databases_linux.py", "portable_disk.py")
INSTALLER_PAYLOAD = {"vendor/ubuntu-24.04-wsl": ("ubuntu-lock.json", "ubuntu-24.04.5-wsl-amd64.wsl"),
                     "vendor/metapool-linux-packages-v21": ("linux-packages-lock.json", "metapool-linux-packages-v21.tar")}


def installer_sources(project_root):
    """Offline new-PC installer: scripts, tiny fixture for the worker, pinned Ubuntu image and Linux packages."""
    root = Path(project_root).resolve(strict=True)
    sources = {"scripts/" + name: regular_file(root / "scripts" / name) for name in INSTALLER_SCRIPTS}
    fixture = root / "tests/fixtures/tiny"
    for name, source in tree_files(fixture, excluded={"__pycache__"}).items():
        if Path(name).suffix not in {".fmi", ".bwt", ".sa", ".pyc"}:
            sources["tests/fixtures/tiny/" + name] = source
    for folder, names in INSTALLER_PAYLOAD.items():
        for name in names:
            sources["linux/" + name] = regular_file(root / folder / name)
    image = json.loads(sources["linux/ubuntu-lock.json"].read_text(encoding="utf-8"))
    if sha256(sources["linux/" + image["file"]]) != image["sha256"]:
        raise ValueError("Bundled Ubuntu image differs from its pin")
    packages = json.loads(sources["linux/linux-packages-lock.json"].read_text(encoding="utf-8"))
    if sha256(sources["linux/" + packages["archive"]]) != packages["archive_sha256"]:
        raise ValueError("Bundled Linux packages differ from their pin")
    return sources


# The windows of the folder, each with an .exe in its root, a .cmd in tools/ and a .pyw in scripts/
APPS = ("MetaPool", "MetaCleaner", "MetaGenus")
# beside MetaPool.exe only what a person opens. The other .cmd files are in tools/, and what the
# launchers themselves start is in scripts/.
TOOLS = "tools/"
TOOLS_README = """What is in this folder (double-click a file, or run it in PowerShell):

MetaPool-cli.cmd, MetaCleaner-cli.cmd   the command line (docs/cli.md)
MetaGenus-cli.cmd                       MetaGenus on the command line (docs/metagenus.md)
Build-nr_euk.cmd                        build or continue a fresh nr_euk (docs/nr_euk_build.md)
Build-viruses.cmd                       build the RefSeq viral database (docs/viruses_build.md)
Collect-MetaPool-logs.cmd               gather the logs of the analyses into one zip, to send for a look
{disk}MetaPool.cmd, MetaCleaner.cmd,
MetaGenus.cmd                           the same as the three .exe files, for a PC that does not let them start
"""
TOOLS_README_DISK = """Attach-MetaPool-Disk.cmd                after plugging in an SSD with the MetaPool Linux disk (docs/portable_disk.md)
Detach-MetaPool-Disk.cmd                before unplugging it
"""


def tools_readme(installer):
    """tools/README.txt; the two disk steps are only in a release folder (built with the installer)."""
    return TOOLS_README.format(disk=TOOLS_README_DISK if installer else "").replace("\n", "\r\n").encode("ascii")


def folder_line(tool):
    """HERE: the MetaPool folder with its last backslash; a file of tools/ is one folder below it."""
    return ('for %%I in ("%~dp0..") do set "HERE=%%~fI\\"\r\n' if tool else 'set "HERE=%~dp0"\r\n')


def install_launcher(fixed=""):
    """Install-MetaPool.cmd; with fixed (e.g. "--attach") a double-click launcher of that step in tools/."""
    return ("@echo off\r\nsetlocal EnableExtensions DisableDelayedExpansion\r\n" + folder_line(bool(fixed)) +
            'set "METAPOOL_PYTHON=%HERE%runtime\\python\\python.exe"\r\n'
            'if not exist "%METAPOOL_PYTHON%" goto missing\r\n'
            'set "PYTHONPATH="\r\nset "PYTHONHOME="\r\n'
            # The same full folder check as MetaPool.exe before anything is installed
            # from this folder into Linux (an incomplete or mixed extraction stops here).
            '"%METAPOOL_PYTHON%" -I -B "%HERE%scripts\\portable_bootstrap.py" >nul\r\n'
            'if errorlevel 1 goto damaged\r\n'
            '"%METAPOOL_PYTHON%" -I -B "%HERE%scripts\\install_new_pc.py" ' + (fixed + " " if fixed else "") + '%*\r\n'
            'pause\r\nexit /b %errorlevel%\r\n:damaged\r\n'
            'echo The MetaPool folder is incomplete or changed. Extract the complete ZIP again into an empty folder.\r\n'
            'pause\r\nexit /b 1\r\n:missing\r\n'
            'echo MetaPool portable Python is missing. Extract the complete folder.\r\npause\r\nexit /b 1\r\n').encode("ascii")


INSTALLER_START = ("MetaPool {version} — first start on a new PC\n\n"
    "1. Extract the whole folder to a short path, e.g. C:\\MetaPool.\n"
    "2. WSL must be present. If it is not: PowerShell as administrator → wsl --install --no-distribution → restart.\n"
    "3. Run once, in this folder (offline, about 5 minutes), choosing a large disk for the Linux disk,\n"
    "   which holds every database (hundreds of GB):  Install-MetaPool.cmd --location E:\\MetaPool\\wsl\n"
    "   It creates the separate WSL system MetaPool-Ubuntu-24.04 with the account metapool;\n"
    "   existing WSL systems are not touched. A newer MetaPool later: Install-MetaPool.cmd --update.\n"
    "4. Open MetaPool.exe. To try it: Database & runtime → Install tiny example.\n"
    "   In its menu, and as programs of this folder: MetaCleaner removes the host's reads, MetaGenus names bacteria\n"
    "   by the 16S gene, fungi by the ITS and other eukaryotes by the 18S gene.\n"
    "   Windows may warn about a program it does not know: More info → Run anyway. If this PC does not let\n"
    "   MetaPool.exe start at all, open tools\\MetaPool.cmd: it does the same.\n"
    "The folder tools\\ has the command line, the database builders and the two steps for a Linux disk on an SSD\n"
    "carried between PCs (docs/portable_disk.md).\n\n"
    "Do not delete the linux/ folder: the window checks every file of this folder at start.\n"
    "Needs: Windows 10/11 with WSL 2; 64 GB RAM for nr_euk 2023 (256 GB for nr_euk 2026); hundreds of GB\n"
    "of disk for databases. A stopped job keeps its parts (Resume). Details: docs/requirements.md.\n"
    "Keep the notices in licenses/ and runtime/python/LICENSE.txt. What others made in this folder, its licenses\n"
    "and where its source is: docs/third_party.md.\n")


def application_sources(project_root, worker_config=None):
    root = Path(project_root).resolve(strict=True)
    sources = {"src/" + name: source for name, source in tree_files(root / "src", excluded={"__pycache__"}, suffix=".py").items()}
    # MetaPool is GPL-3.0-or-later; its license text travels with its source
    for name in ("pyproject.toml", "source-lock.json", "LICENSE", "README.md", "CHANGELOG.md"):
        sources[name] = regular_file(root / name)
    # The pictures the README shows
    for name, source in tree_files(root / "docs/pictures", excluded=set()).items():
        sources["docs/pictures/" + name] = source
    # What MetaPool.exe, MetaCleaner.exe and MetaGenus.exe start (in scripts/), and the source of those three
    for app in APPS:
        sources[f"scripts/{app}.pyw"] = regular_file(root / f"{app}.pyw")
    for name in ("native/launcher/launcher.cs", "native/launcher/launcher.manifest", "scripts/windows_launchers.py"):
        sources[name] = regular_file(root / name)
    if not sources.get("src/metapool/gui/app.py"):
        raise ValueError("MetaPool GUI source is missing")
    sources["scripts/portable_bootstrap.py"] = regular_file(root / "scripts/verify_windows_portable.py")
    # Only documents of the public copy (scripts/make_public_tree.py): a release is published with it (1.0)
    for name in ("kaiju_source_audit.md", "equivalence_report.md", "greedy_runtime_validation.md", "windows_portable_workflow.md",
                 "nr_euk_from_fmi.md", "database_sizing.md", "nr_euk_build.md", "viruses_build.md", "cli.md", "gui.md",
                 "portable_disk.md", "requirements.md", "kaiju_last_letter_bug.md",
                 # what the README's sections on installing, the database, MEM and Greedy, and Kaiju lead to
                 "linux.md", "new_pc_install.md", "database_packages.md", "mem_v2_design.md", "greedy_frontier_v3.md",
                 "greedy_levels_design.md", "kaiju_and_metapool.md", "architecture.md", "metacleaner_reads_design.md",
                 "third_party.md",       # what others made: its licenses and where its source is
                 "read_only_disk.md"):   # the message the worker shows names this file
        sources["docs/" + name] = regular_file(root / "docs" / name)
    # A downloaded Kaiju index -> MetaPool database (run inside the MetaPool WSL system).
    sources["scripts/nr_euk_from_fmi.py"] = regular_file(root / "scripts/nr_euk_from_fmi.py")
    # a database against the Kaiju last-letter error (docs/kaiju_last_letter_bug.md).
    sources["scripts/check_last_letter.py"] = regular_file(root / "scripts/check_last_letter.py")
    # a database of an earlier version -> the 13-bit protein format.
    sources["scripts/convert_database.py"] = regular_file(root / "scripts/convert_database.py")
    # A downloaded Kaiju index used as it is: a database of one part.
    sources["scripts/import_kaiju_index.py"] = regular_file(root / "scripts/import_kaiju_index.py")
    sources["native/fmi_extract/mpfmi.cpp"] = regular_file(root / "native/fmi_extract/mpfmi.cpp")
    # A fresh nr_euk from today's NCBI nr BLAST volumes, on one disk.
    # ... and the viruses database from RefSeq viral genomes (small: a laptop builds it).
    for name in ("build_nr_euk.py", "blastdb_volume.py", "build_viruses.py"):
        sources["scripts/" + name] = regular_file(root / "scripts" / name)
    # Double-click after any shutdown: the build continues where it stopped.
    for name in ("Build-nr_euk.cmd", "Build-viruses.cmd"):
        sources[TOOLS + name] = regular_file(root / "scripts" / name)
    # the log collector (its Linux half beside it) and tools/Collect-MetaPool-logs.cmd, which starts it
    for name in ("collect_logs.ps1", "collect_logs.sh"):
        sources["scripts/" + name] = regular_file(root / "scripts" / name)
    # The command line: MetaPool-cli.cmd on Windows, scripts/metapool inside Linux.
    sources[TOOLS + "MetaPool-cli.cmd"] = regular_file(root / "scripts/MetaPool-cli.cmd")
    sources["scripts/metapool"] = regular_file(root / "scripts/metapool")
    # MetaCleaner: host read removal — command line, Bowtie2 builder and its pin, design.
    sources[TOOLS + "MetaCleaner-cli.cmd"] = regular_file(root / "scripts/MetaCleaner-cli.cmd")
    sources["scripts/metacleaner"] = regular_file(root / "scripts/metacleaner")
    # (the two scripts after it are what every builder of a program's package imports)
    for name in ("build_bowtie2.py", "build_linux_engines.py", "verify_source.py"):
        sources["scripts/" + name] = regular_file(root / "scripts" / name)
    sources["vendor/bowtie2-2.5.5.lock.json"] = regular_file(root / "vendor/bowtie2-2.5.5.lock.json")
    sources["docs/metacleaner_design.md"] = regular_file(root / "docs/metacleaner_design.md")
    # MetaGenus: bacteria, fungi and eukaryotes by one gene — command line, the builders of its programs and their pins, design.
    sources[TOOLS + "MetaGenus-cli.cmd"] = regular_file(root / "scripts/MetaGenus-cli.cmd")
    for name in ("scripts/metagenus", "scripts/build_vsearch.py", "vendor/vsearch-2.33.0.lock.json", "scripts/build_cutadapt.py",
                 "vendor/cutadapt-5.2.lock.json", "scripts/build_itsx.py", "native/itsx/run_itsx.py", "vendor/itsx-1.1.3.lock.json",
                 "vendor/hmmer-3.4.lock.json", "docs/metagenus.md", "docs/amplicon_design.md", "docs/amplicon_review.md",
                 # the trimming of the reads: its guide, the builder of fastp and the pins of what it is built of
                 "docs/trimming.md", "scripts/build_fastp.py", "vendor/fastp-1.4.0.lock.json", "vendor/isa-l-2.32.1.lock.json",
                 "vendor/libdeflate-1.27.lock.json", "vendor/highway-1.4.0.lock.json"):
        sources[name] = regular_file(root / name)
    kaiju = kaiju_source()
    for name in ("kaiju-taxonlistEuk.tsv", "kaiju-excluded-accessions.txt"):
        sources[kaiju + "/util/" + name] = regular_file(root / kaiju / "util" / name)
    # Raw tiny reads and prepared proteins are useful examples; no indices,
    # whole evidence archive, large reference, jobs or engine binaries are copied.
    for name in ("mono.faa", "nodes.dmp", "names.dmp", "reads_source.fna", "pairs_source_1.fna", "pairs_source_2.fna"):
        sources["examples/tiny/" + name] = regular_file(root / "tests/fixtures/tiny" / name)
    if worker_config is not None:
        source = regular_file(Path(worker_config).resolve(strict=True))
        config = json.loads(source.read_text(encoding="utf-8"))
        if not re.fullmatch(r"metapool-wsl-[A-Za-z0-9_-]+", config.get("runtime_id", "")):
            raise ValueError("Worker configuration needs an explicit pinned runtime ID")
        if not config.get("worker_manifest_sha256") or not config.get("runtime_fingerprint"):
            raise ValueError("Worker configuration must pin its runtime manifest and fingerprint")
        sources["wsl-worker.json"] = source
        sources["wsl-workers/" + config["runtime_id"] + ".json"] = source
    return sources


def launcher(app="MetaPool"):
    """tools/MetaPool.cmd, MetaCleaner.cmd or MetaGenus.cmd: what the .exe does, for a PC that does not let it start."""
    choice = "" if app == "MetaPool" else f" --app {app}"
    return ("@echo off\r\nsetlocal EnableExtensions DisableDelayedExpansion\r\n" + folder_line(True) +
            'set "METAPOOL_PYTHON=%HERE%runtime\\python\\pythonw.exe"\r\n'
            'if not exist "%METAPOOL_PYTHON%" goto missing\r\n'
            'set "TCL_LIBRARY=%HERE%runtime\\python\\tcl\\tcl8.6"\r\n'
            'set "TK_LIBRARY=%HERE%runtime\\python\\tcl\\tk8.6"\r\n'
            'set "TCLLIBPATH="\r\nset "PYTHONPATH="\r\nset "PYTHONHOME="\r\n'
            f'start "" "%METAPOOL_PYTHON%" -I -B "%HERE%scripts\\portable_bootstrap.py" --launch{choice}\r\n'
            'exit /b %errorlevel%\r\n:missing\r\n'
            f'echo {app} portable Python is missing. Extract the complete folder.\r\npause\r\nexit /b 1\r\n').encode("ascii")


def collect_launcher():
    """tools/Collect-MetaPool-logs.cmd: scripts/collect_logs.ps1 for this folder; its zip is left in the folder."""
    return ("@echo off\r\nsetlocal EnableExtensions DisableDelayedExpansion\r\n" + folder_line(True) +
            'set "FOLDER=%HERE:~0,-1%"\r\n'      # no last backslash: «"C:\x\"» would swallow the quote
            'if not exist "%HERE%scripts\\collect_logs.ps1" goto missing\r\n'
            'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%HERE%scripts\\collect_logs.ps1" '
            '-MetaPool "%FOLDER%" -To "%FOLDER%" %*\r\n'
            'pause\r\nexit /b %errorlevel%\r\n:missing\r\n'
            'echo The log collector is missing. Extract the complete folder.\r\npause\r\nexit /b 1\r\n').encode("ascii")


def write_json(path, value):
    with Path(path).open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def inventory(folder, pins):
    result = {}
    for relative, source_pin in sorted(pins.items()):
        target = folder / safe_relative(relative)
        if sha256(target) != source_pin["sha256"] or target.stat().st_size != source_pin["size_bytes"]:
            raise ValueError("Copied package file differs from its source pin: " + relative)
        result[relative] = {"sha256": source_pin["sha256"], "size_bytes": source_pin["size_bytes"],
                            "mutable_selection": relative == "wsl-worker.json" or relative.startswith("wsl-workers/")}
    return result


def archive_package(folder, archive):
    archive = Path(archive).absolute()
    if archive.exists() or archive.is_symlink():
        raise FileExistsError("An existing portable archive is preserved")
    files = tree_files(folder)
    # Archive never includes runtime-generated work/runs/databases. A fresh
    # bundle is required, matching its declared initial inventory exactly.
    manifest = json.loads((folder / "portable-manifest.json").read_text(encoding="utf-8"))
    if set(files) != set(manifest["files"]) | {"portable-manifest.json"}:
        raise ValueError("Only an untouched fresh package can be archived")
    for relative, pin in manifest["files"].items():
        if sha256(files[relative]) != pin["sha256"] or files[relative].stat().st_size != pin["size_bytes"]:
            raise ValueError("Portable payload changed before ZIP publication: " + relative)
    archive.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=6, strict_timestamps=False) as outgoing:
        for relative, source in sorted(files.items()):
            safe_relative(relative)
            outgoing.write(source, arcname=relative)
    with zipfile.ZipFile(archive) as incoming:
        if len(incoming.infolist()) != len(files) or incoming.testzip() is not None:
            raise ValueError("Portable ZIP integrity verification failed")
        for item in incoming.infolist():
            safe_relative(item.filename)
            if item.is_dir() or stat.S_IFMT(item.external_attr >> 16) == stat.S_IFLNK:
                raise ValueError("Portable ZIP contains a link or unsupported entry")
            digest = hashlib.sha256()
            with incoming.open(item) as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            if digest.hexdigest() != sha256(files[item.filename]):
                raise ValueError("Portable ZIP differs from package: " + item.filename)
    return {"sha256": sha256(archive), "size_bytes": archive.stat().st_size, "files": len(files)}


def build(destination, *, python_package, project_root=ROOT, worker_config=None, archive=None, installer=False):
    if sys.platform != "win32":
        raise RuntimeError("Build and probe this Windows package on Windows")
    destination = Path(destination).absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Existing portable packages cannot be replaced")
    if archive is not None and (Path(archive).exists() or Path(archive).is_symlink()):
        raise FileExistsError("Existing portable archives cannot be replaced")
    destination.parent.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    unpacked = destination.parent / ("." + destination.name + ".python-" + uuid.uuid4().hex)
    try:
        return assemble(destination, unpack_python(python_package, unpacked), start=start, project_root=project_root, worker_config=worker_config,
                        archive=archive, installer=installer)
    finally:
        shutil.rmtree(unpacked, ignore_errors=True)


def assemble(destination, runtime, *, start, project_root, worker_config, archive, installer):
    """The folder and its ZIP, out of the unpacked Python and this project."""
    staging = destination.parent / ("." + destination.name + ".building-" + uuid.uuid4().hex)
    staging.mkdir()
    sources = runtime_sources(runtime)
    sources.update(application_sources(project_root, worker_config))
    if installer:
        if worker_config is not None:
            raise ValueError("A new-PC package installs its own worker; do not package this PC's selection")
        sources.update(installer_sources(project_root))
    pins = {relative: {"sha256": sha256(source), "size_bytes": source.stat().st_size}
            for relative, source in sources.items()}
    for relative, source in sorted(sources.items()):
        target = staging / safe_relative(relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target, follow_symlinks=False)
    launchers = windows_launchers()
    generated = {**{app + ".exe": launchers.compile_launcher(app, Path(project_root)) for app in launchers.APPS},
                 **{f"{TOOLS}{app}.cmd": launcher(app) for app in APPS},
                 TOOLS + "Collect-MetaPool-logs.cmd": collect_launcher(),
                 TOOLS + "README.txt": tools_readme(installer),
                 "runtime/python/python312._pth": b".\nDLLs\nLib\n",
                 # A folder without the installer (a copy for a PC that already has the MetaPool Linux system)
                 "START_HERE.txt": ("MetaPool — portable folder without the installer\n\n"
                    "Extract the whole folder to a writable place and open MetaPool.exe.\n"
                    "Python/Tk is in the folder; no system Python is needed.\n"
                    "Kaiju runs in the chosen pinned WSL2 runtime; this folder does not install WSL,\n"
                    "the Linux worker or databases (see docs/windows_portable_workflow.md).\n"
                    "Earlier jobs and runtimes are not moved or reassigned automatically.\n"
                    "What others made in this folder, its licenses and sources: docs/third_party.md.\n"
                    "Keep the notices in licenses/ and runtime/python/LICENSE.txt. The Windows binaries are for\n"
                    "Microsoft Windows only; the Microsoft Distributable Code terms are in\n"
                    "licenses/Python-LICENSE.txt and travel with the folder.\n").encode("utf-8")}
    if installer:
        generated["Install-MetaPool.cmd"] = install_launcher()
        # The Linux disk carried between PCs: double-click on arrival / before unplugging
        generated[TOOLS + "Attach-MetaPool-Disk.cmd"] = install_launcher("--attach")
        generated[TOOLS + "Detach-MetaPool-Disk.cmd"] = install_launcher("--detach")
        version = re.search(r'^version\s*=\s*"([^"]+)"', (Path(project_root) / "pyproject.toml").read_text(), re.MULTILINE)[1]
        generated["START_HERE.txt"] = INSTALLER_START.replace("{version}", shown_version(version)).encode("utf-8")
    for relative, data in generated.items():
        (staging / relative).parent.mkdir(parents=True, exist_ok=True)
        (staging / relative).write_bytes(data)
        pins[relative] = {"sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}
    # _pth plus -I avoids user/system/site modules without moving the original
    # runtime. Tcl/Tk uses only the copied script trees, even for Cyrillic paths.
    observed = probe(staging / "runtime/python")
    if not observed["isolated"] or not observed["no_site"] or not observed["dont_write_bytecode"]:
        raise ValueError("Copied Python must use its isolated _pth without site or bytecode writes")
    third = (staging / "docs/third_party.md").read_text(encoding="utf-8")
    unnamed = [text for text in (f"CPython {observed['python_version']} for x64", " ".join(observed["openssl"].split()[:2]),
                                 f"SQLite {observed['sqlite']}", f"Tcl/Tk {observed['tk_versions']['tk']}") if text not in third]
    if unnamed:
        raise ValueError("docs/third_party.md does not name what this Python brings: " + ", ".join(unnamed))
    app_version = re.search(r'^version\s*=\s*"([^"]+)"', (staging / "pyproject.toml").read_text(), re.MULTILINE)
    if not app_version:
        raise ValueError("Application version is missing")
    # START_HERE.txt and the manifest take pyproject.toml, the window and the command
    # line take metapool.__version__; a release with two different numbers is not built
    code_version = re.search(r'^__version__\s*=\s*"([^"]+)"', (staging / "src/metapool/__init__.py").read_text(encoding="utf-8"),
                             re.MULTILINE)
    if not code_version or code_version[1] != app_version[1]:
        raise ValueError(f"pyproject.toml version {app_version[1]} differs from metapool.__version__ "
                         f"{code_version[1] if code_version else '(missing)'}")
    source_files = {name: pins[name] for name in sorted(pins) if name.startswith("src/") or name in {*(f"scripts/{app}.pyw" for app in APPS), "pyproject.toml"}}
    manifest = {"protocol": PROTOCOL, "application": {"name": "MetaPool", "version": app_version[1], "stage": "release"},
                "platform": "windows-x64", "source_manifest_sha256": hashlib.sha256(json.dumps(source_files, sort_keys=True).encode()).hexdigest(),
                "source_files": source_files, "files": inventory(staging, pins),
                "runtime": {key: observed[key] for key in ("python_version", "architecture", "sqlite", "openssl", "tk_versions", "external_os_protection_modules")},
                "external_dependencies": ["Microsoft Windows x64", "selected installed WSL2 distribution", "separate pinned Linux worker/Kaiju/database"],
                "licenses": [name for name in sorted(pins) if name.startswith("licenses/")],
                "large_database_tested": False, "low_ram_certified": False, "clean_other_pc_tested": False,
                "worker_selection_packaged": worker_config is not None, "new_pc_installer": installer,
                "excluded": ["working notes", "third-party site-packages", "system-Python references", "existing jobs/databases", "engine binaries", "large evidence archives", "Tcl demos/Tix", "Python installation/development tools"]}
    write_json(staging / "portable-manifest.json", manifest)
    for relative, source in sources.items():
        if sha256(source) != pins[relative]["sha256"] or source.stat().st_size != pins[relative]["size_bytes"]:
            raise ValueError("Package source changed during build; failed staging is preserved: " + relative)
    # This builder deliberately uses Windows rename's refusal to overwrite.
    os.rename(staging, destination)
    archived = archive_package(destination, archive) if archive is not None else None
    return {"passed": True, "folder": str(destination), "file_count": len(pins),
            "payload_bytes": sum(pin["size_bytes"] for pin in pins.values()),
            "manifest_sha256": sha256(destination / "portable-manifest.json"), "runtime": manifest["runtime"],
            "source_manifest_sha256": manifest["source_manifest_sha256"], "archive": archived,
            "elapsed_seconds": time.monotonic() - start}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--python-package", type=Path, required=True,
                        help="the package of python.org that vendor/python-3.12.10-windows.lock.json names")
    parser.add_argument("--project-root", type=Path, default=ROOT)
    parser.add_argument("--worker-config", type=Path)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--installer", action="store_true", help="Include the offline new-PC installer")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    summary = {"passed": False}
    try:
        summary = build(args.destination, python_package=args.python_package, project_root=args.project_root,
                        worker_config=args.worker_config, archive=args.archive, installer=args.installer)
    except Exception as error:
        summary["error"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        write_json(args.output / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
