"""Build the pinned VSEARCH package for MetaGenus (amplicons of the 16S, the ITS and the 18S).

The release archive named in vendor/vsearch-2.33.0.lock.json (checked by SHA-256)
is unpacked into a new work folder and built with VSEARCH's own Makefiles and
flags. Only the symbols are left out at the link (they name the work folder), so
the same source and compiler give the same program wherever it is built. SSE2,
with SSSE3 chosen at run time by the CPU: one package runs on any x86_64 PC.

VSEARCH loads zlib at run time (dlopen): ldd does not name it, and without
zlib's header the build silently has no .gz support at all. So the header is
required here, libz goes into the package, and the finished package is asked
which libraries it really loads: every one must be the package's own. bzip2 is
off whatever headers this PC has: sequencers write .gz.

Package layout as the Bowtie2 package: bin/ wrapper, libexec/ ELF, runtime/
glibc loader and libraries, source/ the exact release archive, both licence
texts, and tools.json with the SHA-256 of every file (kind "vsearch-tools").
MetaGenus runs VSEARCH as a separate process.

Run inside WSL with native Linux Python:
  python3 -B scripts/build_vsearch.py --sources <folder with vsearch-2.33.0.tar.gz>
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
from pathlib import Path
import platform
import re
import shutil
import struct
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))  # -P, -I and PYTHONSAFEPATH (launch-python) leave it out
from build_bowtie2 import unpack
from build_linux_engines import build_id, launcher, parse_ldd, publish_new_package, run, write_json

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from metapool.engines.kaiju.registry import sha256_file  # noqa: E402
from metapool.results.kaiju_outputs import PinnedPackage  # noqa: E402

KIND = "vsearch-tools"
LOCK = ROOT / "vendor/vsearch-2.33.0.lock.json"
PROGRAM = "vsearch"
ZLIB = "libz.so.1"
DEFAULT_ID = "vsearch-2.33.0-linux-ubuntu24-v1"
# What a user's shell may hold and make or the compiler would take: the build must not depend on it.
BUILD_VARIABLES = {"CC", "CXX", "CFLAGS", "CXXFLAGS", "CPPFLAGS", "LDFLAGS", "LIBS", "MAKEFLAGS", "MFLAGS", "CPATH",
                   "CPLUS_INCLUDE_PATH", "C_INCLUDE_PATH", "LIBRARY_PATH", "GCC_EXEC_PREFIX", "SOURCE_DATE_EPOCH",
                   "RELEASE", "DEBUG", "PROFILE", "COVERAGE", "SANITIZE", "ZLIB", "BZIP2", "BINDIR", "BUILDDIR"}


def loaded_libraries(debug_output: str) -> dict[str, Path]:
    """name -> file of every library a program loaded, those opened at run time too, by the
    dynamic loader's own account (LD_DEBUG=libs)."""
    found = {}
    for line in debug_output.splitlines():
        match = re.fullmatch(r"\s*\d+:\s+calling init: (/.*?)\s*", line)
        if match:
            found[Path(match[1]).name] = Path(match[1])
    if not found:
        raise ValueError("The dynamic loader named no library (LD_DEBUG=libs)")
    return found


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sources", type=Path, required=True, help="folder with the release archive of the lock")
    parser.add_argument("--build-id", type=build_id, default=DEFAULT_ID)
    parser.add_argument("--output-root", type=Path, default=Path.home() / ".local/share/metapool/tools/vsearch")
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
        raise ValueError(f"{archive} is not the pinned VSEARCH {lock['version']} release (SHA-256 differs)")
    target = args.output_root / args.build_id
    if target.exists():
        raise FileExistsError("Never overwrite an existing tools package: " + str(target))
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("LD_") and key not in BUILD_VARIABLES}
    env.update(LC_ALL="C", LANG="C")
    work = args.work_root / (args.build_id + "-" + uuid.uuid4().hex[:12])
    work.mkdir(parents=True, exist_ok=False)
    commands: list[dict] = []
    tree = unpack(archive, work, lock["top_folder"])
    if (tree / "VERSION").read_text(encoding="utf-8").strip() != lock["version"]:
        raise ValueError("The source archive names another version")
    settings = ["BZIP2=0", "LDFLAGS=-s"]
    if run(["make", "-s", "-C", "src", "print-HAVE_ZLIB", *settings], cwd=tree, commands=commands,
           env=env).stdout.strip() != "yes":
        raise RuntimeError("zlib.h is missing (Ubuntu: zlib1g-dev): VSEARCH would be built without .gz support")
    run(["make", "-j", str(args.jobs), "vsearch", *settings], cwd=tree, commands=commands, env=env)
    if sha256_file(archive) != lock["sha256"]:
        raise ValueError("Source archive changed during the build")
    built = tree / "bin" / PROGRAM
    if not built.is_file() or built.read_bytes()[:4] != b"\x7fELF":
        raise ValueError("GNU make did not produce an ELF: " + PROGRAM)

    staging = work / "package"
    for directory in ("bin", "libexec", "runtime", "source"):
        (staging / directory).mkdir(parents=True)
    shutil.copy2(built, staging / "libexec" / PROGRAM)
    dependencies = parse_ldd(run(["ldd", str(built)], cwd=tree, commands=commands, env=env).stdout)
    opened = loaded_libraries(run([str(built), "--version"], cwd=tree, commands=commands,
                                  env={**env, "LD_DEBUG": "libs"}).stderr)
    if ZLIB not in opened:
        raise ValueError("The program did not load zlib")
    dependencies[ZLIB] = opened[ZLIB].resolve()
    for name, path in dependencies.items():
        shutil.copy2(path, staging / "runtime" / name)
    loaders = [name for name in dependencies if name.startswith("ld-linux-x86-64")]
    if len(loaders) != 1:
        raise ValueError("Expected exactly one x86_64 glibc dynamic loader")
    wrapper = staging / "bin" / PROGRAM
    wrapper.write_bytes(launcher(PROGRAM, loaders[0]))
    wrapper.chmod(0o755)

    version = run([str(wrapper), "--version"], cwd=staging, commands=commands, env=env)
    version_lines = [line.strip() for line in (version.stdout + version.stderr).splitlines() if line.strip()]
    if not any(line.startswith(f"vsearch v{lock['version']}_linux_x86_64") for line in version_lines):
        raise ValueError("Unexpected VSEARCH version: " + repr(version_lines[:2]))
    # The loader itself, not the wrapper: the shell's own libraries would be in the answer.
    own = loaded_libraries(run([str(staging / "runtime" / loaders[0]), "--library-path", str(staging / "runtime"),
                                str(staging / "libexec" / PROGRAM), "--version"], cwd=staging, commands=commands,
                               env={**env, "LD_DEBUG": "libs"}).stderr)
    foreign = {name: str(path) for name, path in own.items() if path.parent != staging / "runtime"}
    if foreign or ZLIB not in own:
        raise ValueError(f"The package loads libraries that are not its own: {foreign or 'no zlib'}")
    records = ">a;size=3;\nACGTTGCAACGTTGCAACGTTGCAACGTTGCAACGTTGCA\n>b;size=1;\nTTGCAACGTTGCAACGTTGCAACGTTGCAACGTTGCAACG\n"
    (work / "plain.fasta").write_text(records, encoding="ascii")
    with gzip.open(work / "packed.fasta.gz", "wt", encoding="ascii") as out:
        out.write(records)
    answers = [run([str(wrapper), "--fastx_uniques", str(work / name), "--sizein", "--sizeout", "--fastaout", "-"],
                   cwd=work, commands=commands, env=env).stdout for name in ("plain.fasta", "packed.fasta.gz")]
    if answers[0] != answers[1] or answers[0].count(">") != 2:
        raise ValueError("A .gz file is not read as the plain one")

    shutil.copy2(archive, staging / "source" / lock["archive"])
    for name in ("LICENSE.txt", "LICENSE_GNU_GPL3.txt"):
        shutil.copy2(tree / name, staging / name)
    toolchain = run(["g++", "--version"], cwd=work, commands=commands, env=env).stdout.splitlines()[0]
    write_json(staging / "build-commands.json", commands)
    files = {path.relative_to(staging).as_posix(): sha256_file(path)
             for path in sorted(staging.rglob("*")) if path.is_file()}
    write_json(staging / "tools.json", {
        "schema_version": 1, "kind": KIND, "build_id": args.build_id, "version": lock["version"],
        "executables": {PROGRAM: f"bin/{PROGRAM}"},
        "source_archive": f"source/{lock['archive']}", "source_sha256": lock["sha256"], "source_url": lock["url"],
        "source_commit": lock["commit"], "make_settings": settings, "compression": {"gzip": True, "bzip2": False},
        "toolchain": toolchain, "platform": "linux", "architecture": "x86_64", "license": lock["license"],
        "runtime_loading": "pinned-glibc-loader-and-library-path", "files": files})
    package = PinnedPackage(staging, "tools.json", sha256_file(staging / "tools.json"), KIND)
    package.verify()
    args.output_root.mkdir(parents=True, exist_ok=True)
    publish_new_package(staging, target)
    PinnedPackage(target, "tools.json", package.manifest_sha256, KIND).verify()
    shutil.rmtree(tree)  # the unpacked tree and objects; the archive itself is in the package
    size = sum(path.stat().st_size for path in target.rglob("*") if path.is_file())
    result = {"status": "built", "package": str(target), "tools_json_sha256": package.manifest_sha256,
              "program_sha256": files[f"libexec/{PROGRAM}"], "program_bytes": (target / "libexec" / PROGRAM).stat().st_size,
              "package_bytes": size, "libraries": sorted(own), "toolchain": toolchain}
    write_json(work / "result.json", result)
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
