"""Build a pinned MetaPool native tools package: mpmem (MEM v2 coordinator),
mpgreedy (Greedy coordinator over all parts), mpfmi (proteins from a Kaiju .fmi) or mppack (the
packed proteins of the disk-saving build).

Compiles the tool's C++ source with the system g++ and packages it like
the Kaiju helper tools: bin/ wrapper, libexec/ ELF, runtime/ glibc loader and
libraries, the source, and tools.json with the SHA-256 of every file
(kind "metapool-native-tools"). The package lives outside the engine registry
(default ~/.local/share/metapool/tools/metapool/<build-id>).

Run with native Linux Python, e.g. inside WSL: python3 -B scripts/build_mpmem.py [--tool mpgreedy]
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import platform
import shutil
import struct
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))  # -P, -I and PYTHONSAFEPATH (launch-python) leave it out
from build_linux_engines import build_id, launcher, parse_ldd, publish_new_package, run, write_json

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from metapool.engines.kaiju.registry import sha256_file
from metapool.results.kaiju_outputs import PinnedPackage
from metapool.kaiju_pins import SOURCE as KAIJU_SOURCE

KIND = "metapool-native-tools"
# tool -> (source, C++ standard, protocol, default build ID)
TOOLS = {"mpmem": (ROOT / "native/mem_merge/mpmem.cpp", "c++17", "metapool-mem-v2-coordinator-1",
                   "mpmem-v7-linux-ubuntu24-v2"),  # v2: checked writes; v3: 13-bit residues;
         # v5: single-fold and single-decide, MEM in one pass per part; v6: the packed proteins read
         # page by page when they do not fit in memory (PackReads in the shared header); v7: a disk read
         # error, a cut row or a damaged offset is an error (the same answers for whole files)
         "mpgreedy": (ROOT / "native/greedy/mpgreedy.cpp", "c++20", "metapool-greedy-coordinator-1",
                      "mpgreedy-v12-linux-ubuntu24-v2"),  # v2: Greedy by levels; v3: 13-bit residues;
         # v5: the B checks of one candidate in one batch; v6: score sets in the chunk input;
         # v7: the B requests of one candidate in one row; v8: fold reads its answers buffered,
         # without a vector per row, and a read error of any input is an error; v9: `prepare`, a chunk's
         # input written from Kaiju's -P rows (results/greedy_native.native_prepare); v10: the level tables of
         # the planner and the oracle replay in one open-addressing table (the same bytes, half the planner's time);
         # v11: the packed proteins read page by page when they do not fit in memory;
         # v12: a disk read error, a cut row or a damaged offset is an error (the same answers for whole files)
         "mpfmi": (ROOT / "native/fmi_extract/mpfmi.cpp", "c++17", "metapool-fmi-extract-1",
                   "mpfmi-v2-linux-ubuntu24-v2"),  # v2: an index cut inside its names is refused, not a crash
         # the split, part FASTA and restore of the disk-saving build (database/native_pack.py)
         # v2: the taxonomy's taxids from the Python (--known), bounds of every name offset
         "mppack": (ROOT / "native/pack/mppack.cpp", "c++17", "metapool-pack-2", "mppack-v2-linux-ubuntu24-v2")}
# v4: the packed residue code of mpmem and mpgreedy in one shared header
# (tails compared a decoded block at a time), copied next to the source and pinned.
HEADERS = {"mpmem": [ROOT / "native/common/packed_residues.hpp"],
           "mpgreedy": [ROOT / "native/common/packed_residues.hpp"], "mpfmi": [],
           "mppack": [ROOT / "native/common/sha256.hpp"]}
# mppack hashes in two threads besides the main one
FLAGS = {"mppack": ["-pthread"]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tool", choices=sorted(TOOLS), default="mpmem")
    parser.add_argument("--build-id", type=build_id)
    parser.add_argument("--output-root", type=Path, default=Path.home() / ".local/share/metapool/tools/metapool")
    parser.add_argument("--work-root", type=Path, default=Path.home() / "metapool-builds")
    args = parser.parse_args()
    source, standard, protocol_name, default_id = TOOLS[args.tool]
    tool = args.tool
    args.build_id = args.build_id or default_id
    if sys.platform != "linux" or platform.machine() != "x86_64" or struct.calcsize("l") != 8:
        raise RuntimeError("This builder requires Linux x86_64 LP64")
    for command in ("g++", "ldd"):
        if shutil.which(command) is None:
            raise RuntimeError("Missing Linux dependency: " + command)
    target = args.output_root / args.build_id
    if target.exists():
        raise FileExistsError("Never overwrite an existing tools package: " + str(target))
    env = {key: value for key, value in os.environ.items() if not key.startswith("LD_")}
    env.update(LC_ALL="C", LANG="C")
    work = args.work_root / (args.build_id + "-" + uuid.uuid4().hex[:12])
    work.mkdir(parents=True, exist_ok=False)
    staging = work / "package"
    commands: list[dict] = []
    source_sha = sha256_file(source)
    shutil.copy2(source, work / f"{tool}.cpp")
    headers = {header.name: sha256_file(header) for header in HEADERS[tool]}
    for header in HEADERS[tool]:
        shutil.copy2(header, work / header.name)
    run(["g++", "-O2", f"-std={standard}", "-Wall", "-Wextra", *FLAGS.get(tool, []), "-o", tool, f"{tool}.cpp"], cwd=work,
        commands=commands, env=env)
    if sha256_file(work / f"{tool}.cpp") != source_sha or any(
            sha256_file(work / name) != digest for name, digest in headers.items()):
        raise ValueError("Source changed during the build")
    for directory in ("bin", "libexec", "runtime", "source"):
        (staging / directory).mkdir(parents=True)
    shutil.copy2(work / tool, staging / f"libexec/{tool}")
    shutil.copy2(work / f"{tool}.cpp", staging / f"source/{tool}.cpp")
    for name in headers:
        shutil.copy2(work / name, staging / "source" / name)
    dependencies = parse_ldd(run(["ldd", str(work / tool)], cwd=work, commands=commands, env=env).stdout)
    loaders = [name for name in dependencies if name.startswith("ld-linux-x86-64")]
    if len(loaders) != 1:
        raise ValueError("Expected exactly one x86_64 glibc dynamic loader")
    for name, path in dependencies.items():
        shutil.copy2(path, staging / "runtime" / name)
    wrapper = staging / f"bin/{tool}"
    wrapper.write_bytes(launcher(tool, loaders[0]))
    wrapper.chmod(0o755)
    protocol = run([str(wrapper), "--protocol"], cwd=staging, commands=commands, env=env).stdout.strip()
    if protocol != protocol_name:
        raise ValueError(f"Unexpected {tool} protocol: " + protocol)
    shutil.copy2(ROOT / KAIJU_SOURCE / "LICENSE", staging / "LICENSE")
    toolchain = run(["g++", "--version"], cwd=work, commands=commands, env=env).stdout.splitlines()[0]
    write_json(staging / "build-commands.json", commands)
    files = {path.relative_to(staging).as_posix(): sha256_file(path)
             for path in sorted(staging.rglob("*")) if path.is_file()}
    write_json(staging / "tools.json", {
        "schema_version": 1, "kind": KIND, "build_id": args.build_id, "protocol": protocol_name,
        "executables": {tool: f"bin/{tool}"}, "source_sha256": source_sha,
        **({"header_sha256": headers} if headers else {}), "toolchain": toolchain,
        "platform": "linux", "architecture": "x86_64", "license": "GPL-3.0-or-later",
        "runtime_loading": "pinned-glibc-loader-and-library-path", "files": files})
    package = PinnedPackage(staging, "tools.json", sha256_file(staging / "tools.json"), KIND)
    package.verify()
    args.output_root.mkdir(parents=True, exist_ok=True)
    publish_new_package(staging, target)
    PinnedPackage(target, "tools.json", package.manifest_sha256, KIND).verify()
    write_json(work / "result.json", {"status": "built", "package": str(target),
                                      "tools_json_sha256": package.manifest_sha256})
    print("Built " + str(target), flush=True)


if __name__ == "__main__":
    main()
