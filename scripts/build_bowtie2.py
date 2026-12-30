"""Build the pinned Bowtie2 package for MetaCleaner (host read removal).

The release archive named in vendor/bowtie2-2.5.5.lock.json (checked by SHA-256)
is unpacked into a new work folder and built with Bowtie2's own GNU make rules:
bowtie2-align-s (the aligner) and bowtie2-build-s (the index builder). Default
flags of upstream: an SSE2 build plus an AVX2 variant chosen at run time by the
CPU, so one package runs on any x86_64 PC. No zstd, no SRA, no libsais.

Package layout as the Kaiju helper tools: bin/ wrappers, libexec/ ELF, runtime/
glibc loader and libraries, source/ the exact release archive (GPL-3.0
corresponding source), LICENSE, and tools.json with the SHA-256 of every file
(kind "bowtie2-tools"). MetaCleaner runs both programs as separate processes.

Run inside WSL with native Linux Python:
  python3 -B scripts/build_bowtie2.py --sources <folder with bowtie2-2.5.5.tar.gz>
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import struct
import sys
import tarfile
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))  # -P, -I and PYTHONSAFEPATH (launch-python) leave it out
from build_linux_engines import build_id, launcher, parse_ldd, publish_new_package, run, write_json

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from metapool.engines.kaiju.registry import sha256_file  # noqa: E402
from metapool.results.kaiju_outputs import PinnedPackage  # noqa: E402

KIND = "bowtie2-tools"
LOCK = ROOT / "vendor/bowtie2-2.5.5.lock.json"
PROGRAMS = ("bowtie2-align-s", "bowtie2-build-s")
DEFAULT_ID = "bowtie2-2.5.5-linux-ubuntu24-v1"


def unpack(archive: Path, destination: Path, top: str) -> Path:
    """Regular files and folders only, all under the expected top folder."""
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        for member in members:
            parts = Path(member.name).parts
            if not parts or parts[0] != top or ".." in parts or member.name.startswith("/"):
                raise ValueError("Unexpected path in the source archive: " + member.name)
            if not (member.isfile() or member.isdir()):
                if member.issym() or member.islnk():
                    continue  # links are not build inputs of the two programs
                raise ValueError("Unexpected member type in the source archive: " + member.name)
        tar.extractall(destination, members=[m for m in members if m.isfile() or m.isdir()], filter="data")
    return destination / top


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sources", type=Path, required=True, help="folder with the release archive of the lock")
    parser.add_argument("--build-id", type=build_id, default=DEFAULT_ID)
    parser.add_argument("--output-root", type=Path, default=Path.home() / ".local/share/metapool/tools/bowtie2")
    parser.add_argument("--work-root", type=Path, default=Path.home() / "metapool-builds")
    parser.add_argument("--jobs", type=int, default=max(1, min(8, os.cpu_count() or 1)))
    args = parser.parse_args()
    if sys.platform != "linux" or platform.machine() != "x86_64" or struct.calcsize("l") != 8:
        raise RuntimeError("This builder requires Linux x86_64 LP64")
    for command in ("g++", "make", "ldd"):
        if shutil.which(command) is None:
            raise RuntimeError("Missing Linux dependency: " + command)
    lock = json.loads(LOCK.read_text(encoding="utf-8"))
    archive = args.sources / lock["archive"]
    if sha256_file(archive) != lock["sha256"]:
        raise ValueError(f"{archive} is not the pinned Bowtie2 {lock['version']} release (SHA-256 differs)")
    target = args.output_root / args.build_id
    if target.exists():
        raise FileExistsError("Never overwrite an existing tools package: " + str(target))
    env = {key: value for key, value in os.environ.items() if not key.startswith("LD_")}
    env.update(LC_ALL="C", LANG="C")
    work = args.work_root / (args.build_id + "-" + uuid.uuid4().hex[:12])
    work.mkdir(parents=True, exist_ok=False)
    commands: list[dict] = []
    tree = unpack(archive, work, lock["top_folder"])
    run(["make", "-j", str(args.jobs), *PROGRAMS], cwd=tree, commands=commands, env=env)
    if sha256_file(archive) != lock["sha256"]:
        raise ValueError("Source archive changed during the build")
    staging = work / "package"
    for directory in ("bin", "libexec", "runtime", "source"):
        (staging / directory).mkdir(parents=True)
    loaders = set()
    for program in PROGRAMS:
        built = tree / program
        if not built.is_file() or built.read_bytes()[:4] != b"\x7fELF":
            raise ValueError("GNU make did not produce an ELF: " + program)
        shutil.copy2(built, staging / "libexec" / program)
        dependencies = parse_ldd(run(["ldd", str(built)], cwd=tree, commands=commands, env=env).stdout)
        for name, path in dependencies.items():
            if not (staging / "runtime" / name).exists():
                shutil.copy2(path, staging / "runtime" / name)
        loaders.update(name for name in dependencies if name.startswith("ld-linux-x86-64"))
    if len(loaders) != 1:
        raise ValueError("Expected exactly one x86_64 glibc dynamic loader")
    loader = loaders.pop()
    for program in PROGRAMS:
        wrapper = staging / "bin" / program
        wrapper.write_bytes(launcher(program, loader))
        wrapper.chmod(0o755)
    version = run([str(staging / "bin/bowtie2-align-s"), "--version"], cwd=staging, commands=commands, env=env).stdout
    if f"version {lock['version']}" not in version.splitlines()[0]:
        raise ValueError("Unexpected Bowtie2 version: " + version.splitlines()[0])
    built_version = run([str(staging / "bin/bowtie2-build-s"), "--version"], cwd=staging, commands=commands, env=env).stdout
    if f"version {lock['version']}" not in built_version.splitlines()[0]:
        raise ValueError("Unexpected bowtie2-build version: " + built_version.splitlines()[0])
    shutil.copy2(archive, staging / "source" / lock["archive"])
    shutil.copy2(tree / "LICENSE", staging / "LICENSE")
    toolchain = run(["g++", "--version"], cwd=work, commands=commands, env=env).stdout.splitlines()[0]
    write_json(staging / "build-commands.json", commands)
    files = {path.relative_to(staging).as_posix(): sha256_file(path)
             for path in sorted(staging.rglob("*")) if path.is_file()}
    write_json(staging / "tools.json", {
        "schema_version": 1, "kind": KIND, "build_id": args.build_id, "version": lock["version"],
        "executables": {program: f"bin/{program}" for program in PROGRAMS},
        "source_archive": f"source/{lock['archive']}", "source_sha256": lock["sha256"], "source_url": lock["url"],
        "version_output": version.splitlines()[:6], "toolchain": toolchain,
        "platform": "linux", "architecture": "x86_64", "license": lock["license"],
        "runtime_loading": "pinned-glibc-loader-and-library-path", "files": files})
    package = PinnedPackage(staging, "tools.json", sha256_file(staging / "tools.json"), KIND)
    package.verify()
    args.output_root.mkdir(parents=True, exist_ok=True)
    publish_new_package(staging, target)
    PinnedPackage(target, "tools.json", package.manifest_sha256, KIND).verify()
    shutil.rmtree(tree)  # the unpacked tree and objects; the archive itself is in the package
    write_json(work / "result.json", {"status": "built", "package": str(target),
                                      "tools_json_sha256": package.manifest_sha256})
    print(json.dumps({"built": str(target), "tools_json_sha256": package.manifest_sha256,
                      "version": version.splitlines()[0]}), flush=True)


if __name__ == "__main__":
    main()
