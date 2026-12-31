"""Build the pinned fastp package for «Trim…» (adapters and poor ends cut off the reads).

The four archives named in vendor/ (fastp and the three libraries it needs, each
checked by SHA-256) are unpacked into a new work folder and built without nasm,
cmake or autoconf: g++, gcc and make are enough.

- isa-l: the plain C of its igzip part, by its own Makefile (arch=noarch). Its
  faster assembler needs nasm; reading is not what fastp waits for.
- libdeflate and highway: the source files of their libraries, compiled one by one.
- fastp: its own Makefile and flags. With all three libraries as archives it links
  one static program, as its authors' own release is; only the symbols are left out
  at the link (they name the work folder).

highway chooses the processor's vectors at run time. The kinds this program may
take are SSE2, SSSE3, SSE4 and AVX2; AVX-512 is left out, so that no PC runs a
path that was not compared with the others.

Package layout: bin/fastp (static, so no loader and no libraries beside it),
source/ the four archives, their licence texts, and tools.json with the SHA-256
of every file (kind "fastp-tools"). MetaPool runs fastp as a separate process.

Run inside WSL with native Linux Python:
  python3 -B scripts/build_fastp.py --sources <folder with the four archives>
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
from pathlib import Path
import platform
import shutil
import struct
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))  # -P, -I and PYTHONSAFEPATH (launch-python) leave it out
from build_bowtie2 import unpack
from build_linux_engines import build_id, publish_new_package, run, write_json

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from metapool.engines.kaiju.registry import sha256_file  # noqa: E402
from metapool.results.kaiju_outputs import PinnedPackage  # noqa: E402

KIND = "fastp-tools"
PROGRAM = "fastp"
LOCKS = ("fastp-1.4.0", "isa-l-2.32.1", "libdeflate-1.27", "highway-1.4.0")
DEFAULT_ID = "fastp-1.4.0-linux-ubuntu24-v1"
NO_AVX512 = "-DHWY_DISABLED_TARGETS=(HWY_AVX3|HWY_AVX3_DL|HWY_AVX3_ZEN4|HWY_AVX3_SPR|HWY_AVX10_2)"
DEFLATE = ("adler32", "crc32", "deflate_compress", "deflate_decompress", "gzip_compress", "gzip_decompress", "utils", "x86/cpu_features")
HIGHWAY = ("abort", "aligned_allocator", "per_target", "print", "targets", "timer")
LICENCES = {"fastp-1.4.0": ("LICENSE", "LICENSE-fastp.txt"), "isa-l-2.32.1": ("LICENSE", "LICENSE-isa-l.txt"),
            "libdeflate-1.27": ("COPYING", "LICENSE-libdeflate.txt"), "highway-1.4.0": ("LICENSE", "LICENSE-highway.txt")}
# What a user's shell may hold and make or the compiler would take: the build must not depend on it.
BUILD_VARIABLES = {"CC", "CXX", "AS", "AR", "CFLAGS", "CXXFLAGS", "CPPFLAGS", "LDFLAGS", "LD_FLAGS", "LIBS", "MAKEFLAGS", "MFLAGS", "CPATH",
                   "CPLUS_INCLUDE_PATH", "C_INCLUDE_PATH", "LIBRARY_PATH", "GCC_EXEC_PREFIX", "SOURCE_DATE_EPOCH", "PREFIX", "BINDIR",
                   "INCLUDE_DIRS", "LIBRARY_DIRS", "PKG_CONFIG", "PKG_CONFIG_PATH", "STATIC_FLAGS", "STATIC_LD_FLAGS", "arch", "units"}


def pairs_of_reads() -> tuple[str, str]:
    """2,500 pairs whose fragment is shorter than a read, so that the adapter is read at the end: what comes out is known."""
    one, two, comp = [], [], str.maketrans("ACGT", "TGCA")
    state = 1
    for number in range(2500):
        letters = []
        for _ in range(100):
            state = (state * 1103515245 + 12345) % (1 << 31)
            letters.append("ACGT"[state >> 16 & 3])
        piece = "".join(letters)
        for lines, text, adapter in ((one, piece, "AGATCGGAAGAGCACACGTCTGAACTCCAGTCA"), (two, piece.translate(comp)[::-1], "AGATCGGAAGAGCGTCGTGTAGGGAAAGAGTGT")):
            lines.append(f"@r{number}\n{text}{adapter[:20]}\n+\n{'I' * 120}\n")
    return "".join(one), "".join(two)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sources", type=Path, required=True, help="folder with the four archives of the locks")
    parser.add_argument("--build-id", type=build_id, default=DEFAULT_ID)
    parser.add_argument("--output-root", type=Path, default=Path.home() / ".local/share/metapool/tools/fastp")
    parser.add_argument("--work-root", type=Path, default=Path.home() / "metapool-builds")
    parser.add_argument("--jobs", type=int, default=max(1, min(8, os.cpu_count() or 1)))
    args = parser.parse_args()
    if sys.platform != "linux" or platform.machine() != "x86_64" or struct.calcsize("l") != 8:
        raise RuntimeError("This builder requires Linux x86_64 LP64")
    for command in ("gcc", "g++", "make", "ar", "ldd"):
        if shutil.which(command) is None:
            raise RuntimeError("Missing Linux dependency: " + command)
    locks = {name: json.loads((ROOT / "vendor" / f"{name}.lock.json").read_text(encoding="utf-8")) for name in LOCKS}
    archives = {name: args.sources / lock["archive"] for name, lock in locks.items()}

    def verified() -> None:
        for name, lock in locks.items():
            if sha256_file(archives[name]) != lock["sha256"]:
                raise ValueError(f"{archives[name]} is not the pinned {lock['name']} {lock['version']} (SHA-256 differs)")
    verified()
    target = args.output_root / args.build_id
    if target.exists():
        raise FileExistsError("Never overwrite an existing tools package: " + str(target))
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("LD_") and key not in BUILD_VARIABLES}
    env.update(LC_ALL="C", LANG="C")
    work = args.work_root / (args.build_id + "-" + uuid.uuid4().hex[:12])
    work.mkdir(parents=True, exist_ok=False)
    commands: list[dict] = []
    trees = {}
    for name, lock in locks.items():
        (work / name).mkdir()
        trees[name] = unpack(archives[name], work / name, lock["top_folder"])
    fastp, isal, deflate, highway = (trees[name] for name in LOCKS)
    include, library = work / "include", work / "lib"
    (include / "isa-l").mkdir(parents=True)
    library.mkdir()

    run(["make", "-s", "-f", "Makefile.unx", "arch=noarch", "units=igzip", "-j", str(args.jobs), "lib"], cwd=isal, commands=commands, env=env)
    shutil.copy2(isal / "bin/isa-l.a", library / "libisal.a")
    shutil.copy2(isal / "include/igzip_lib.h", include / "isa-l/igzip_lib.h")

    def archive(tree: Path, compiler: list[str], sources: list[str], into: str) -> None:
        objects = []
        for source in sources:
            objects.append(source.replace("/", "_").rsplit(".", 1)[0] + ".o")
            run([*compiler, "-c", source, "-o", objects[-1]], cwd=tree, commands=commands, env=env)
        run(["ar", "rcsD", str(library / into), *objects], cwd=tree, commands=commands, env=env)
    archive(deflate, ["gcc", "-O2", "-DNDEBUG", "-std=c99", "-D_ANSI_SOURCE", "-fvisibility=hidden", "-I."],
            [f"lib/{name}.c" for name in DEFLATE], "libdeflate.a")
    shutil.copy2(deflate / "libdeflate.h", include / "libdeflate.h")
    archive(highway, ["g++", "-O2", "-DNDEBUG", "-std=c++17", "-DHWY_STATIC_DEFINE", NO_AVX512, "-fno-exceptions", "-I."],
            [f"hwy/{name}.cc" for name in HIGHWAY], "libhwy.a")

    flags = {**env, "CXXFLAGS": f"-DHWY_STATIC_DEFINE '{NO_AVX512}'", "LD_FLAGS": "-s"}
    settings = [f"INCLUDE_DIRS={include} {highway}", f"LIBRARY_DIRS={library}", "PKG_CONFIG=false"]
    run(["make", "-s", "-j", str(args.jobs), PROGRAM, *settings], cwd=fastp, commands=commands, env=flags)
    verified()
    built = fastp / PROGRAM
    if not built.is_file() or built.read_bytes()[:4] != b"\x7fELF":
        raise ValueError("GNU make did not produce an ELF: " + PROGRAM)
    if "not a dynamic executable" not in (said := run(["ldd", str(built)], cwd=work, commands=commands, env=env, check=False)).stdout + said.stderr:
        raise ValueError("fastp was not linked static: a library was not found")

    staging = work / "package"
    for directory in ("bin", "source"):
        (staging / directory).mkdir(parents=True)
    program = staging / "bin" / PROGRAM
    shutil.copy2(built, program)
    program.chmod(0o755)
    version = run([str(program), "--version"], cwd=staging, commands=commands, env=env)
    if (version.stdout + version.stderr).strip() != f"fastp {locks[LOCKS[0]]['version']}":
        raise ValueError("Unexpected fastp version: " + repr(version.stdout + version.stderr))
    own = run([str(program), "test"], cwd=fastp, commands=commands, env=env)        # its tests read files of its source
    if "ALL PASSED" not in own.stdout + own.stderr or "FAILED" in own.stdout + own.stderr:
        raise ValueError("fastp's own tests did not pass: " + (own.stdout + own.stderr)[-600:])
    # a pair that reads into the adapter comes out as the fragment itself; the same bytes on two threads and on five
    for path, text in zip((work / "in.1.fq.gz", work / "in.2.fq.gz"), pairs_of_reads()):
        with gzip.open(path, "wt", encoding="ascii") as out:
            out.write(text)
    answers = []
    for threads in ("2", "5"):
        out = [work / f"out{threads}.{one}.fq.gz" for one in "12"]
        run([str(program), "-i", str(work / "in.1.fq.gz"), "-I", str(work / "in.2.fq.gz"), "-o", str(out[0]), "-O", str(out[1]), "--thread", threads,
             "--dont_eval_duplication", "-j", str(work / "own.json"), "-h", str(work / "own.html")], cwd=work, commands=commands, env=env)
        answers.append([path.read_bytes() for path in out])
    if answers[0] != answers[1]:
        raise ValueError("The archives depend on the number of threads")
    for data in answers[0]:
        letters = gzip.decompress(data).decode("ascii").splitlines()[1::4]
        if len(letters) != 2500 or {len(line) for line in letters} != {100}:
            raise ValueError("The adapters were not cut off")

    for name, lock in locks.items():
        shutil.copy2(archives[name], staging / "source" / lock["archive"])
        source, into = LICENCES[name]
        shutil.copy2(trees[name] / source, staging / into)
        (staging / into).chmod(0o644)
    toolchain = run(["g++", "--version"], cwd=work, commands=commands, env=env).stdout.splitlines()[0]
    write_json(staging / "build-commands.json", commands)
    files = {path.relative_to(staging).as_posix(): sha256_file(path)
             for path in sorted(staging.rglob("*")) if path.is_file()}
    write_json(staging / "tools.json", {
        "schema_version": 1, "kind": KIND, "build_id": args.build_id, "version": locks[LOCKS[0]]["version"],
        "executables": {PROGRAM: f"bin/{PROGRAM}"},
        "sources": {lock["name"]: {"version": lock["version"], "archive": f"source/{lock['archive']}", "sha256": lock["sha256"],
                                   "url": lock["url"], "commit": lock["commit"], "license": lock["license"]} for lock in locks.values()},
        "vectors": ["SSE2", "SSSE3", "SSE4", "AVX2"], "linked": "static", "toolchain": toolchain, "platform": "linux",
        "architecture": "x86_64", "license": locks[LOCKS[0]]["license"], "files": files})
    package = PinnedPackage(staging, "tools.json", sha256_file(staging / "tools.json"), KIND)
    package.verify()
    args.output_root.mkdir(parents=True, exist_ok=True)
    publish_new_package(staging, target)
    PinnedPackage(target, "tools.json", package.manifest_sha256, KIND).verify()
    for tree in trees.values():
        shutil.rmtree(tree)  # the unpacked trees and objects; the archives themselves are in the package
    size = sum(path.stat().st_size for path in target.rglob("*") if path.is_file())
    result = {"status": "built", "package": str(target), "tools_json_sha256": package.manifest_sha256,
              "program_sha256": files[f"bin/{PROGRAM}"], "program_bytes": (target / "bin" / PROGRAM).stat().st_size,
              "package_bytes": size, "toolchain": toolchain}
    write_json(work / "result.json", result)
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
