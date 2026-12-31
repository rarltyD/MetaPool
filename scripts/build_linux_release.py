"""Build MetaPool's release for computers that run Linux themselves: MetaPool-<version>-linux-x86_64.tar.gz.

    python scripts/build_linux_release.py --out <folder>/MetaPool-1.1-linux-x86_64.tar.gz --output <new folder>

Runs on Windows or Linux, with git. Every source file is read from the commit (HEAD, --commit), not from the
checkout: the release is that commit, with Linux line ends, whatever the checkout has. To it are added the pinned
Linux packages (vendor/metapool-linux-packages-v21, scripts/build_linux_bundle.py) and the Python that the worker
runs with (vendor/metapool-linux-python, scripts/bundle_linux_python.py --archive), each checked against its lock.
Every program among them must find the libraries it names in the archive itself: nothing is taken from the system.
Owners, times and rights in the archive are fixed, so the same commit gives the same bytes. SHA256SUMS inside
names every file; install.sh checks it. The commit's own files must be committed: nothing is taken otherwise.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import re
import struct
import subprocess
import sys
import tarfile
import time

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ROOT / "vendor/metapool-linux-packages-v21"
PYTHON = ROOT / "vendor/metapool-linux-python"
FROM_SCRIPTS = {"scripts/linux/install.sh": "install.sh", "scripts/linux/window.sh": ("MetaPool", "MetaCleaner", "MetaGenus"),
                "scripts/linux/environment.sh": "scripts/linux/environment.sh",
                **{f"scripts/linux/{name}": f"tools/{name}" for name in
                   ("metapool", "metacleaner", "metagenus", "build-nr_euk", "build-viruses")}}
INSTALLER = ("install_linux.py", "install_new_pc.py", "install_new_pc_linux.py", "install_wsl_worker.py",
             "bundle_linux_python.py", "move_databases_linux.py", "portable_disk.py")
PROGRAMS = {"install.sh", "MetaPool", "MetaCleaner", "MetaGenus"}
START = """MetaPool {version} for Linux

You need: a 64-bit Intel or AMD computer with Linux, bash, 3 GB of disk for MetaPool itself and tens to hundreds
of GB for a database. No internet and no administrator rights.

1. Unpack the archive into a folder of its own and keep that folder: the window runs from it.
2. In a terminal, in this folder, choosing a disk with room for the databases:

       ./install.sh --location /data/metapool

   (without --location: ~/metapool-data). It takes about a minute.
3. ./MetaPool opens the window. It needs Python 3.10 or newer with Tk from your system; if that is missing, it
   names the command that installs it (on Ubuntu: sudo apt install python3-tk). To try MetaPool: Database &
   runtime -> Install tiny example.
   Without a screen: tools/metapool --help (docs/cli.md) needs neither Tk nor Python.

tools/ has the command line of MetaPool, MetaCleaner and MetaGenus and the two database builders.
A newer MetaPool later: unpack it into a new folder and run there ./install.sh --update (with the same --location).
To remove MetaPool: delete this folder and the folder with its data.

Checked on Ubuntu 24.04. The programs bring all their libraries, so other Linux systems should run them too.
What others made in this archive, its licenses and where its source is: docs/third_party.md.
"""


def git(*arguments) -> bytes:
    return subprocess.run(["git", "-C", str(ROOT), "-c", "core.autocrlf=false", *arguments], check=True,
                          capture_output=True).stdout


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def portable():
    spec = importlib.util.spec_from_file_location("metapool_portable_builder", ROOT / "scripts/build_windows_portable.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def names(commit: str) -> dict[str, str]:
    """{path in the release: path in the repository}: what the Windows release has of the program, its documents
    and examples, less what is for Windows only, and the Linux files."""
    chosen = {}
    for name, source in portable().application_sources(ROOT).items():
        if name.endswith((".cmd", ".exe")) or name.startswith("native/launcher/") or name in {
                "scripts/windows_launchers.py", "scripts/portable_bootstrap.py", "docs/windows_portable_workflow.md",
                "docs/portable_disk.md", "docs/read_only_disk.md",
                "scripts/collect_logs.ps1", "scripts/collect_logs.sh"}:      # the Windows release's log collector
            continue
        chosen[name] = Path(source).resolve().relative_to(ROOT).as_posix()
    for source, targets in FROM_SCRIPTS.items():
        for target in (targets,) if isinstance(targets, str) else targets:
            chosen[target] = source
    chosen.update({"scripts/" + name: "scripts/" + name for name in INSTALLER})
    chosen.pop("scripts/metapool", None)        # tools/metapool does it here
    chosen.pop("scripts/metacleaner", None)
    chosen.pop("scripts/metagenus", None)
    # the names were read from this folder, the files come from the commit: it may have some that are not here
    program = git("ls-tree", "-r", "-z", "--name-only", commit, "src/", "docs/pictures/").decode("utf-8").split("\0")
    absent = {path for path in program if path.endswith((".py", ".png"))} - set(chosen.values())
    if absent:
        raise SystemExit("In the commit and not in this folder: " + ", ".join(sorted(absent)))
    fixture = "tests/fixtures/tiny"
    for path in git("ls-tree", "-r", "--name-only", commit, fixture + "/").decode("utf-8").splitlines():
        if Path(path).suffix not in {".fmi", ".bwt", ".sa", ".pyc"}:
            chosen[path] = path
    return chosen


def from_commit(commit: str, paths) -> dict[str, bytes]:
    """The bytes of each path in the commit."""
    found = {}
    with tarfile.open(fileobj=io.BytesIO(git("archive", "--format=tar", commit))) as tar:
        wanted = set(paths)
        for member in tar:
            if member.isfile() and member.name in wanted:
                found[member.name] = tar.extractfile(member).read()
    missing = wanted - set(found)
    if missing:
        raise SystemExit("Not in the commit: " + ", ".join(sorted(missing)))
    return found


def locked(folder: Path, lock_name: str) -> tuple[dict, bytes]:
    lock = json.loads((folder / lock_name).read_text(encoding="utf-8"))
    data = (folder / lock["archive"]).read_bytes()
    if digest(data) != lock["archive_sha256"]:
        raise SystemExit(f"{folder / lock['archive']} differs from its lock")
    return lock, data


def libraries_named(program: bytes) -> set[str]:
    """The shared libraries that a Linux program or module names (DT_NEEDED); none for any other file."""
    if program[:5] != b"\x7fELF\x02":
        return set()
    table, (size, count) = struct.unpack_from("<Q", program, 32)[0], struct.unpack_from("<HH", program, 54)
    headers = [struct.unpack_from("<IIQQQQ", program, table + number * size) for number in range(count)]
    entries = [struct.unpack_from("<QQ", program, at) for kind, _, offset, _, _, length in headers if kind == 2     # PT_DYNAMIC
               for at in range(offset, offset + length, 16)]
    names = [value for tag, value in entries if tag == 1]       # DT_NEEDED: where the name begins in the table of names
    if not names:
        return set()
    address = next(value for tag, value in entries if tag == 5)         # DT_STRTAB
    start = next(address - first + offset for kind, _, offset, first, _, length in headers     # PT_LOAD
                 if kind == 1 and first <= address < first + length)
    return {program[start + name:program.index(b"\0", start + name)].decode("ascii") for name in names}


def brings_its_libraries(content: dict[str, bytes], packages: bytes) -> int:
    """cutadapt's modules name libpthread.so.0, which the archive did not hold. On the Linux it was made on the system's own was taken and all
    was well; an older one's does not fit the archive's C library, and MetaGenus could not work there. So: every program finds what it names in the
    runtime/ folder of its package, or with the Python that runs it. The number of programs looked at."""
    beside = "linux/python/libraries/"
    python = {name.removeprefix(beside) for name in content if name.startswith(beside)}
    programs = {name: data for name, data in content.items() if name.startswith("linux/python/")}
    with tarfile.open(fileobj=io.BytesIO(packages)) as tar:
        programs.update((member.name, tar.extractfile(member).read()) for member in tar if member.isfile())
    own: dict[str, set[str]] = {}       # of a package, engines/kaiju/<build> or tools/<of what>/<build>
    for name in programs:
        if name.split("/")[3:4] == ["runtime"]:
            own.setdefault(name.rsplit("/runtime/", 1)[0], set()).add(name.rsplit("/", 1)[1])
    looked = [name for name, data in programs.items() if data[:4] == b"\x7fELF"]
    for name in looked:
        missing = libraries_named(programs[name]) - own.get("/".join(name.split("/")[:3]), python)
        if missing:
            raise SystemExit(f"{name} names libraries that the archive does not bring: {', '.join(sorted(missing))}")
    return len(looked)


def files(commit: str) -> tuple[dict[str, bytes], set[str], str]:
    """({path: bytes}, the programs among them, the version)."""
    chosen = names(commit)
    sources = from_commit(commit, chosen.values())
    content = {name: sources[path] for name, path in chosen.items()}
    version = re.search(r'^version\s*=\s*"([^"]+)"', content["pyproject.toml"].decode("utf-8"), re.MULTILINE)[1]
    in_code = re.search(r'^__version__\s*=\s*"([^"]+)"', content["src/metapool/__init__.py"].decode("utf-8"), re.MULTILINE)[1]
    if version != in_code:
        raise SystemExit(f"pyproject.toml says {version}, metapool.__version__ says {in_code}")
    programs = {name for name in content if name in PROGRAMS or name.startswith("tools/")}
    for name in sorted(programs):
        if not content[name].startswith(b"#!/bin/bash\n") or b"\r" in content[name]:
            raise SystemExit(f"{name} is not a Linux script with Linux line ends")
    lock, archive = locked(PACKAGES, "linux-packages-lock.json")
    content["linux/" + lock["archive"]] = archive
    content["linux/linux-packages-lock.json"] = (PACKAGES / "linux-packages-lock.json").read_bytes()
    lock, archive = locked(PYTHON, "linux-python-lock.json")
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for member in tar:
            if not member.isfile() or not member.name.startswith("python/") or ".." in Path(member.name).parts:
                raise SystemExit("Unexpected entry in the Python bundle: " + member.name)
            content["linux/" + member.name] = tar.extractfile(member).read()
            if member.mode & 0o100:
                programs.add("linux/" + member.name)
    if digest(content["linux/python/bundle-manifest.json"]) != lock["bundle_manifest_sha256"]:
        raise SystemExit("The Python bundle's inventory differs from its lock")
    content["START_HERE.txt"] = START.replace("{version}", portable().shown_version(version)).encode("utf-8")
    content["SHA256SUMS"] = "".join(f"{digest(content[name])}  {name}\n" for name in sorted(content)).encode("utf-8")
    return content, programs, version


def write(out: Path, folder: str, content: dict[str, bytes], programs: set[str], when: int) -> None:
    with out.open("xb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=6, mtime=when) as packed, \
            tarfile.open(fileobj=packed, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name in sorted(content):
            info = tarfile.TarInfo(f"{folder}/{name}")
            info.size, info.mtime, info.mode = len(content[name]), when, 0o755 if name in programs else 0o644
            info.uname = info.gname = "root"
            tar.addfile(info, io.BytesIO(content[name]))


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--out", type=Path, required=True, help="the new .tar.gz")
    cli.add_argument("--output", type=Path, required=True, help="a new folder for the record of the build")
    cli.add_argument("--commit", default="HEAD")
    args = cli.parse_args()
    if args.out.exists():
        cli.error(f"{args.out} exists")
    started = time.monotonic()
    commit = git("rev-parse", args.commit).decode().strip()
    when = int(git("show", "-s", "--format=%ct", commit))
    content, programs, version = files(commit)
    looked = brings_its_libraries(content, content[f"linux/{PACKAGES.name}.tar"])
    args.output.mkdir(parents=True)
    write(args.out, f"MetaPool-{portable().shown_version(version)}-linux", content, programs, when)
    archive = digest(args.out.read_bytes())
    summary = {"passed": True, "commit": commit, "version": version, "archive": args.out.name, "archive_sha256": archive,
               "archive_size_bytes": args.out.stat().st_size, "files": len(content), "programs": sorted(programs),
               "programs_with_their_libraries": looked,
               "unpacked_bytes": sum(map(len, content.values())), "sha256sums_sha256": digest(content["SHA256SUMS"]),
               "elapsed_seconds": round(time.monotonic() - started, 1)}
    (args.output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in summary.items() if key != "programs"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
