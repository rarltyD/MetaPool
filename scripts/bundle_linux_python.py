"""Copy a complete local Linux Python runtime into a new immutable package.

No downloads, package installation or changes to the source Python take place.
The launcher uses the copied ELF, stdlib, loader and ldd dependency closure.
The Linux kernel, /bin/bash and external OS data remain explicit dependencies.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from metapool.core.files import publish_directory, staging_directory

ARCHIVE = "metapool-linux-python.tar"
EXCLUDED_DIRECTORIES = {"__pycache__", "site-packages", "dist-packages"}
# asked for only while a program runs, so `ldd` of Python and its modules does not name them; without them here the system's own
# were taken, and an older system's do not fit this C library. libgcc_s.so.1 is opened by glibc itself when a thread is ended from
# inside (one that still waits as the program ends): without it glibc aborts the program. The other four are empty since glibc 2.34, but
# modules compiled for an earlier one (cutadapt's, which this Python runs) still name them.
ASKED_LATER = ("libgcc_s.so.1", "libpthread.so.0", "libdl.so.2", "librt.so.1", "libutil.so.1")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def clean_environment() -> dict:
    env = {name: value for name, value in os.environ.items()
           if not name.startswith(("LD_", "PYTHON")) and name != "GLIBC_TUNABLES"}
    env.update(PATH="/usr/bin:/bin", LC_ALL="C.UTF-8")
    return env


def command(argv: list[str], *, env=None) -> str:
    result = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                            timeout=30, shell=False,
                            env=clean_environment() if env is None else env)
    if result.returncode:
        # The child's own message is the cause; CalledProcessError would drop it.
        message = (result.stderr.strip() or result.stdout.strip())[-2000:]
        raise RuntimeError(f"{argv[0]} exited {result.returncode}: {message}")
    return result.stdout


def parse_dependencies(text: str, *, allow_static=False) -> dict[str, Path]:
    found = {}
    for line in text.splitlines():
        if "not found" in line:
            raise ValueError("Unresolved Python ELF dependency: " + line)
        if allow_static and line.strip() == "statically linked":
            continue
        match = re.fullmatch(r"\s*(?:(\S+)\s+=>\s+)?(/\S+)\s+\(0x[0-9a-f]+\)\s*", line)
        if match:
            name = match[1] or Path(match[2]).name
            if not re.fullmatch(r"[A-Za-z0-9_.+-]+", name):
                raise ValueError("Unsafe dependency name: " + name)
            found[name] = Path(match[2]).resolve(strict=True)
        elif line.strip() and "linux-vdso" not in line:
            raise ValueError("Unsupported Python ldd output: " + line)
    if not found and not allow_static:
        raise ValueError("Expected a dynamically linked Python executable")
    return found


def stdlib_files(stdlib: Path) -> dict[str, Path]:
    """Resolve file aliases into copies; keep every installed stdlib module."""
    result = {}
    for folder, dirs, names in os.walk(stdlib, followlinks=False):
        dirs[:] = sorted(name for name in dirs if name not in EXCLUDED_DIRECTORIES)
        for name in dirs:
            if (Path(folder) / name).is_symlink():
                raise ValueError("Unexpected stdlib directory symlink: " + str(Path(folder) / name))
        for name in sorted(names):
            if name.endswith((".pyc", ".pyo")):
                continue
            source = Path(folder) / name
            resolved = source.resolve(strict=True)
            if not stat.S_ISREG(resolved.stat().st_mode):
                raise ValueError("Python runtime source must be a regular file: " + str(source))
            result[source.relative_to(stdlib).as_posix()] = source
    if "os.py" not in result or "encodings/__init__.py" not in result:
        raise ValueError("A complete installed Python standard library is required")
    return result


def package_owners(paths: list[Path]) -> set[str]:
    # Debian's merged-/usr paths can differ from the paths recorded by dpkg.
    patterns = {str(path) for path in paths}
    patterns.update(str(path)[4:] for path in paths if str(path).startswith("/usr/lib/"))
    owners = set()
    patterns = sorted(patterns)
    for offset in range(0, len(patterns), 150):
        result = subprocess.run(["/usr/bin/dpkg-query", "-S", *patterns[offset:offset + 150]],
                                capture_output=True, text=True, encoding="utf-8",
                                timeout=30, env=clean_environment(), shell=False)
        # 1 means at least one exact alternative was not registered by dpkg.
        if result.returncode not in {0, 1}:
            raise RuntimeError("Cannot identify copied runtime package owners")
        for line in result.stdout.splitlines():
            if ": " in line:
                owner, _ = line.split(": ", 1)
                diversion = re.fullmatch(r"diversion by (\S+) (?:from|to)", owner)
                if diversion:
                    owner = diversion[1]
                for name in owner.split(", "):
                    if not re.fullmatch(r"[a-z0-9][a-z0-9+.-]*(?::[a-z0-9]+)?", name):
                        raise ValueError("Unsupported dpkg owner record: " + line)
                    owners.add(name)
    if not owners:
        raise RuntimeError("No package provenance for the local Python runtime")
    return owners


def launcher(loader: str, binary: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_.+-]+", loader) or not re.fullmatch(r"python3\.[0-9]+", binary):
        raise ValueError("Unsafe runtime launcher filename")
    return ("#!/bin/bash\n"
            "set -e\n"
            'for METAPOOL_LD_NAME in "${!LD_@}"; do unset "$METAPOOL_LD_NAME"; done\n'
            "unset GLIBC_TUNABLES PYTHONSTARTUP PYTHONINSPECT PYTHONUSERBASE\n"
            'METAPOOL_PYTHON_ROOT="$(cd -- "${BASH_SOURCE[0]%/*}" && pwd -P)"\n'
            'export PYTHONHOME="$METAPOOL_PYTHON_ROOT"\n'
            "export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1 PYTHONSAFEPATH=1\n"
            f'exec "$METAPOOL_PYTHON_ROOT/libraries/{loader}" '
            '--library-path "$METAPOOL_PYTHON_ROOT/libraries" '
            f'"$METAPOOL_PYTHON_ROOT/bin/{binary}" -S "$@"\n').encode("utf-8")


def plan_python() -> dict:
    if sys.platform != "linux" or sys.version_info[:2] != (3, 12):
        raise RuntimeError("This first bundle supports the inspected native Linux Python 3.12 only")
    start = time.monotonic()
    binary = Path(sys.executable).resolve(strict=True)
    stdlib = Path(sysconfig.get_path("stdlib")).resolve(strict=True)
    if binary.read_bytes()[:4] != b"\x7fELF":
        raise ValueError("The running Python must provide a regular ELF executable")
    candidates = stdlib_files(stdlib)
    sources = {"bin/python3.12": binary}
    sources.update({"lib/python3.12/" + relative: source for relative, source in candidates.items()})
    dependencies, observations = {}, []

    def follow(source: Path) -> None:
        if source.resolve(strict=True).read_bytes()[:4] != b"\x7fELF":
            raise ValueError("Python extension is not an ELF: " + str(source))
        text = command(["/usr/bin/ldd", str(source.resolve(strict=True))])
        observations.append({"source": str(source), "ldd": text})
        for name, path in parse_dependencies(text, allow_static=source != binary).items():
            if name in dependencies and dependencies[name] != path:
                raise ValueError("Conflicting Python dependency: " + name)
            dependencies[name] = path
    for source in [binary] + [path for name, path in candidates.items() if name.endswith(".so")]:
        follow(source)
    for name in ASKED_LATER:
        source = dependencies["libc.so.6"].parent / name
        follow(source)
        dependencies[name] = source.resolve(strict=True)
    loaders = [name for name in dependencies if name.startswith("ld-linux-x86-64")]
    if len(loaders) != 1:
        raise ValueError("Expected one inspected x86_64 glibc loader")
    sources.update({"libraries/" + name: source for name, source in dependencies.items()})
    owners = package_owners([path.resolve(strict=True) for path in sources.values()] + list(sources.values()))
    packages = command(["/usr/bin/dpkg-query", "-W", "-f=${binary:Package}\t${Version}\t${Architecture}\n", *sorted(owners)])
    for package in sorted({owner.split(":", 1)[0] for owner in owners}):
        copyright_file = Path("/usr/share/doc") / package / "copyright"
        if not copyright_file.is_file():
            raise FileNotFoundError("Missing copied runtime package copyright: " + package)
        sources["licenses/" + package + "/copyright"] = copyright_file
    for license_file in sorted(Path("/usr/share/common-licenses").iterdir()):
        if license_file.is_file():
            sources["licenses/common/" + license_file.name] = license_file
    sources["provenance/bundle_linux_python.py"] = Path(__file__).resolve(strict=True)
    return {"sources": sources, "loader": loaders[0], "python_version": sys.version,
            "stdlib": str(stdlib), "binary": str(binary), "packages": packages.splitlines(),
            "ldd_observations": observations, "plan_elapsed_seconds": time.monotonic() - start,
            "stdlib_file_count": len(candidates), "dependency_count": len(dependencies)}


SMOKE_CODE = r'''
import ctypes, hashlib, json, os, pathlib, sqlite3, sys, zlib
assert hashlib.sha256(b"metapool").hexdigest() == "13fd87972cbb99c9b31ce71cfb4f83154fe6cd3cd1926a86b7c1689dcb3adf62"
assert zlib.decompress(zlib.compress(b"whole-reference")) == b"whole-reference"
db=sqlite3.connect(":memory:")
assert db.execute("select 2+3").fetchone() == (5,)
assert ctypes.CDLL(None).getpid() == os.getpid()
for name in sys.argv[1:]: ctypes.CDLL(name)  # ASKED_LATER: they come from this folder too (shared_libraries)
print(json.dumps({"version":sys.version,"executable":sys.executable,"prefix":sys.prefix,
 "path":sys.path,"sqlite_version":sqlite3.sqlite_version,"no_site":sys.flags.no_site,
 "dont_write_bytecode":sys.dont_write_bytecode,
 "shared_libraries":sorted({line.split()[-1] for line in pathlib.Path("/proc/self/maps").read_text().splitlines()
                             if line.split()[-1].startswith("/") and ".so" in line.split()[-1]})}))
'''


def neutral(path: Path) -> str:
    return str(path).replace(str(ROOT), "<MetaPool>")


def bundle_python(destination: str | Path, *, on_progress=None) -> dict:
    """Return absolute launch/ELF paths and the complete relative hash inventory."""
    start = time.monotonic()
    destination = Path(destination).absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Existing Python runtime cannot be replaced")
    destination = destination.resolve()
    plan = plan_python()
    # this script lies in a checkout, whose folder may name an account: a release carries the inventory (1.0)
    pins = {relative: {"source_path": neutral(source),
                       "resolved_source_path": neutral(source.resolve(strict=True)),
                       "sha256": sha256(source), "size_bytes": source.stat().st_size}
            for relative, source in plan["sources"].items()}
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = staging_directory(destination.parent, ".python.building-")
    if on_progress is not None:
        on_progress("Copying pinned Python executable, stdlib and dependency closure")
    for relative, source in plan["sources"].items():
        target = staging / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target, follow_symlinks=True)
        if sha256(target) != pins[relative]["sha256"]:
            raise ValueError("Python source changed while copying: " + str(source))
    launch = staging / "launch-python"
    launch.write_bytes(launcher(plan["loader"], "python3.12"))
    launch.chmod(0o755)
    # Keep explicit worker PYTHONPATH out of the package smoke. -S and the
    # pinned home prevent imports of user/system dist-packages and site hooks.
    smoke = json.loads(command([str(launch), "-c", SMOKE_CODE, *ASKED_LATER]))
    if (smoke["version"] != plan["python_version"]
            or smoke["executable"] != str(staging / "bin/python3.12")
            or smoke["prefix"] != str(staging) or smoke["no_site"] != 1):
        raise ValueError("Bundled Python version/executable/stdlib differs from the copied runtime")
    if any(not Path(path).is_relative_to(staging) for path in smoke["shared_libraries"]):
        raise ValueError("Bundled Python smoke loaded an unpinned shared library")
    inventory = {path.relative_to(staging).as_posix(): sha256(path)
                 for path in sorted(staging.rglob("*")) if path.is_file()}
    metadata = {key: value for key, value in plan.items() if key != "sources"}
    metadata.update(schema_version=1, files_sha256=inventory, source_pins=pins,
                    launch_path="launch-python", executable_path="bin/python3.12",
                    os_dependencies=["Linux kernel", "/bin/bash", "external OS data requested by stdlib APIs (e.g. certificates, timezone and terminal databases)"],
                    exclusions=sorted(EXCLUDED_DIRECTORIES) + ["*.pyc", "*.pyo"],
                    automatic_site_import=False, smoke=smoke)
    manifest = staging / "bundle-manifest.json"
    manifest.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    inventory["bundle-manifest.json"] = sha256(manifest)
    def verify_before_publication():
        current_stdlib = stdlib_files(Path(plan["stdlib"]))
        expected_stdlib = {name[len("lib/python3.12/"):]: source
                           for name, source in plan["sources"].items() if name.startswith("lib/python3.12/")}
        if current_stdlib != expected_stdlib:
            raise ValueError("Python standard library inventory changed during bundling")
        current_packages = command(["/usr/bin/dpkg-query", "-W", "-f=${binary:Package}\t${Version}\t${Architecture}\n",
                                    *[row.split("\t", 1)[0] for row in plan["packages"]]])
        if current_packages.splitlines() != plan["packages"]:
            raise ValueError("Python runtime package versions changed during bundling")
        for relative, source in plan["sources"].items():
            pin = pins[relative]
            if (neutral(source.resolve(strict=True)) != pin["resolved_source_path"]
                    or source.stat().st_size != pin["size_bytes"] or sha256(source) != pin["sha256"]):
                raise ValueError("Python source changed during bundling: " + str(source))
        for relative, expected in inventory.items():
            if sha256(staging / relative) != expected:
                raise ValueError("Copied Python package changed before publication")
    publish_directory(staging, destination, check_cancelled=verify_before_publication)
    return {"schema_version": 1, "python_launch_path": str(destination / "launch-python"),
            "python_executable": str(destination / "bin/python3.12"),
            "manifest_path": str(destination / "bundle-manifest.json"),
            "manifest_sha256": inventory["bundle-manifest.json"], "files_sha256": inventory,
            "python_version": plan["python_version"], "stdlib_file_count": plan["stdlib_file_count"],
            "dependency_count": plan["dependency_count"], "file_count": len(inventory),
            "bytes": sum(path.stat().st_size for path in destination.rglob("*") if path.is_file()),
            "elapsed_seconds": time.monotonic() - start}


def copy_bundle(source: str | Path, destination: str | Path) -> dict:
    """A bundle made by bundle_python (the Linux release carries one) copied to a new place, every file
    checked against the bundle's own inventory; the same description as bundle_python gives."""
    start = time.monotonic()
    source, destination = Path(source).resolve(strict=True), Path(destination).absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Existing Python runtime cannot be replaced")
    manifest = source / "bundle-manifest.json"
    metadata = json.loads(manifest.read_text(encoding="utf-8"))
    inventory = dict(metadata["files_sha256"], **{manifest.name: sha256(manifest)})
    found = {path.relative_to(source).as_posix() for path in source.rglob("*") if not path.is_dir()}
    if metadata.get("schema_version") != 1 or found != set(inventory):
        raise ValueError("The Python bundle has other files than its inventory")
    for relative, expected in inventory.items():
        origin, target = source / relative, destination / relative
        if origin.is_symlink():
            raise ValueError("The Python bundle contains a link: " + relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(origin, target)
        if sha256(target) != expected:
            raise ValueError("The Python bundle differs from its inventory: " + relative)
    launch = destination / metadata["launch_path"]
    smoke = json.loads(command([str(launch), "-c", SMOKE_CODE, *ASKED_LATER]))
    if smoke["version"] != metadata["python_version"] or any(
            not Path(path).is_relative_to(destination) for path in smoke["shared_libraries"]):
        raise ValueError("The copied Python is another version or loads a library from outside its folder")
    return {"schema_version": 1, "python_launch_path": str(launch),
            "python_executable": str(destination / metadata["executable_path"]),
            "manifest_path": str(destination / manifest.name), "manifest_sha256": inventory[manifest.name],
            "files_sha256": inventory, "python_version": metadata["python_version"],
            "stdlib_file_count": metadata["stdlib_file_count"], "dependency_count": metadata["dependency_count"],
            "file_count": len(inventory), "bytes": sum((destination / name).stat().st_size for name in inventory),
            "elapsed_seconds": time.monotonic() - start}


def pack_bundle(folder: Path) -> dict:
    """A new bundle of this system's Python as one tar with the hash of every file beside it."""
    folder = Path(folder).absolute()
    folder.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix="metapool-python-") as temporary:
        root = Path(temporary) / "python"
        made = bundle_python(root)

        def plain(info):
            info.uid = info.gid = info.mtime = 0
            info.uname = info.gname = "root"
            info.mode = 0o755 if info.mode & 0o100 else 0o644
            return info
        with tarfile.open(folder / ARCHIVE, "x", format=tarfile.PAX_FORMAT) as tar:
            for name in sorted(made["files_sha256"]):
                tar.add(root / name, arcname="python/" + name, filter=plain)
    lock = {"schema_version": 1, "archive": ARCHIVE, "archive_sha256": sha256(folder / ARCHIVE),
            "archive_size_bytes": (folder / ARCHIVE).stat().st_size, "python_version": made["python_version"],
            "bundle_manifest_sha256": made["manifest_sha256"], "file_count": made["file_count"]}
    (folder / "linux-python-lock.json").write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")
    return lock


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--destination", type=Path)
    choice.add_argument("--inspect", action="store_true")
    choice.add_argument("--archive", type=Path, metavar="FOLDER",
                        help="Pack a new bundle for the Linux release (scripts/build_linux_release.py): "
                             f"{ARCHIVE} and its lock in this new folder")
    args = parser.parse_args()
    if args.inspect:
        plan = plan_python()
        result = {key: value for key, value in plan.items() if key not in {"sources", "ldd_observations"}}
        result.update(source_file_count=len(plan["sources"]),
                      bytes=sum(path.stat().st_size for path in plan["sources"].values()),
                      resolved_symlinks=[str(path) for path in plan["sources"].values() if path.is_symlink()])
    elif args.archive:
        result = pack_bundle(args.archive)
    else:
        result = bundle_python(args.destination)
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
