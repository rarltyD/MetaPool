"""Build isolated Linux Kaiju packages from the pinned, unchanged vendor tree.

Run with native Linux Python (including Python inside WSL2). This command does
not install OS dependencies, download databases, update or overwrite engines.
Ordinary GNU make compiles a verified LF copy; only an explicitly selected
patchset changes that copy. Dynamic ELF files use a package-local loader and
libraries. /bin/sh and the Linux kernel remain explicit OS dependencies.
"""

from __future__ import annotations

import argparse
import ctypes
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))  # -P, -I and PYTHONSAFEPATH (launch-python) leave it out
from verify_source import verify_source

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from metapool.engines.kaiju.adapter import KaijuAdapter
from metapool.engines.kaiju.registry import EngineRegistry, sha256_file
from metapool import kaiju_pins

VARIANTS = {
    "upstream": None,
    "mem-lengths-v1": "global-search-mem-lengths-v1",
    "mem-lengths-v2": "global-search-mem-lengths-v2",  # -Y, the single pass
    "greedy-frontier-v3": "global-search-greedy-frontier-v3",
    "greedy-frontier-v4": "global-search-greedy-frontier-v4",  # the v3 answers in threads
    "greedy-frontier-v5": "global-search-greedy-frontier-v5",  # B suffixes once, --prefetch
    "mem-lengths-v3": "global-search-mem-lengths-v3",  # v2 over the index read in place
    "greedy-frontier-v6": "global-search-greedy-frontier-v6",  # v5 over the index read in place
    "mem-lengths-v4": "global-search-mem-lengths-v4",  # v3, and the checkpoint an index leaves out
    "greedy-frontier-v7": "global-search-greedy-frontier-v7",  # v6, and the same
}
# Frontier variants: added worker source and the protocol its --protocol prints.
FRONTIER = {
    "greedy-frontier-v3": ("greedy-frontier-v3/worker.cpp", "kaiju-greedy-frontier-v3"),
    "greedy-frontier-v4": ("greedy-frontier-v4/worker.cpp", "kaiju-greedy-frontier-v4"),
    "greedy-frontier-v5": ("greedy-frontier-v5/worker.cpp", "kaiju-greedy-frontier-v5"),
    "greedy-frontier-v6": ("greedy-frontier-v6/worker.cpp", "kaiju-greedy-frontier-v6"),
    "greedy-frontier-v7": ("greedy-frontier-v7/worker.cpp", "kaiju-greedy-frontier-v7"),
}
# MEM lengths/listing variants (-W, -Q) and those with the single pass (-Y).
MEM_LENGTHS = ("mem-lengths-v1", "mem-lengths-v2", "mem-lengths-v3", "mem-lengths-v4")
MEM_SINGLE_PASS = ("mem-lengths-v2", "mem-lengths-v3", "mem-lengths-v4")
TARGETS = {
    "kaiju": "kaiju",
    "mergeOutputs": "kaiju-mergeOutputs",
    "mkbwt": "kaiju-mkbwt",
    "mkfmi": "kaiju-mkfmi",
}
ELF_INPUTS = {
    "kaiju": "src/kaiju",
    "kaiju-mergeOutputs": "src/kaiju-mergeOutputs",
    "kaiju-mkbwt": "src/bwt/mkbwt",
    "kaiju-mkfmi": "src/bwt/mkfmi",
}


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")


def build_id(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
        raise argparse.ArgumentTypeError("Build ID must be a single safe version-folder name")
    return value


def neutral(text: str) -> str:
    """A path as the package may say it: the package travels in every release, and a checkout's folder names the
    account it was built under (1.0)."""
    return text.replace(str(ROOT), "<MetaPool>").replace(str(Path.home()), "~")


def run(argv: list[str], *, cwd: Path, commands: list[dict], env: dict[str, str],
        check: bool = True) -> subprocess.CompletedProcess:
    print("Running " + repr(argv), flush=True)
    result = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=1800)
    commands.append({"argv": [neutral(text) for text in argv], "cwd": neutral(str(cwd)), "returncode": result.returncode,
                     "stdout": neutral(result.stdout), "stderr": neutral(result.stderr)})
    if check and result.returncode:
        raise RuntimeError(f"Command failed ({result.returncode}): {argv!r}\n{result.stderr}\n{result.stdout}")
    return result


def copy_source(lock: dict, tree: Path) -> dict[str, str]:
    """Copy exactly the verified tracked inputs, excluding old local objects."""
    source_hashes = {}
    for name, expected in lock["files_sha256_lf"].items():
        data = (ROOT / kaiju_pins.SOURCE / name).read_bytes().replace(b"\r\n", b"\n")
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError("Pinned source changed while copying: " + name)
        target = tree / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        source_hashes[name] = expected
    # The root makefile is deliberately lowercase; bwt/Makefile is uppercase.
    if not (tree / "src/makefile").is_file() or not (tree / "src/bwt/Makefile").is_file():
        raise ValueError("Pinned upstream makefile names differ")
    return source_hashes


def apply_patchset(name: str, tree: Path, commands: list[dict], env: dict[str, str]) -> dict:
    metadata = json.loads((ROOT / "patches/kaiju" / (name + ".json")).read_text(encoding="utf-8"))
    patch = ROOT / "patches/kaiju" / (name + ".patch")
    if sha256_file(patch) != metadata["patch_sha256"]:
        raise ValueError("Patch SHA-256 differs from pinned metadata")
    lock = json.loads((ROOT / "source-lock.json").read_text(encoding="utf-8"))
    if metadata["upstream_commit"] != lock["commit"] or metadata["patchset"] != name:
        raise ValueError("Patchset identifies another upstream commit/name")
    for relative, hashes in metadata["source_files"].items():
        if sha256_file(tree / relative) != hashes["base_sha256"]:
            raise ValueError("Unexpected patch base: " + relative)
    # Apply from ROOT with a relative directory, avoiding Git cwd/repo path
    # interpretation when the build tree lives below an existing checkout.
    if tree.is_relative_to(ROOT):
        directory = tree.relative_to(ROOT).as_posix()
        for flags in (["--check"], []):
            run(["git", "apply", *flags, "--directory=" + directory, str(patch)],
                cwd=ROOT, commands=commands, env=env)
    else:
        # A native Linux work root (outside any checkout): plain git apply there.
        for flags in (["--check"], []):
            run(["git", "apply", *flags, str(patch)], cwd=tree, commands=commands, env=env)
    for relative, hashes in metadata["source_files"].items():
        if sha256_file(tree / relative) != hashes["patched_sha256"]:
            raise ValueError("Unexpected patched source: " + relative)
    for relative, expected in metadata.get("added_files", {}).items():
        source = ROOT / "patches/kaiju" / relative
        data = source.read_bytes()
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError("Added worker source changed: " + relative)
        destination = tree / "metapool-patches" / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
    return metadata


def parse_ldd(text: str) -> dict[str, Path]:
    dependencies = {}
    for line in text.splitlines():
        if "not found" in line:
            raise ValueError("Unresolved ELF dependency: " + line)
        match = re.fullmatch(r"\s*(?:(\S+)\s+=>\s+)?(/\S+)\s+\(0x[0-9a-f]+\)\s*", line)
        if match:
            name = match[1] or Path(match[2]).name
            dependencies[name] = Path(match[2]).resolve()
        elif line.strip() and "linux-vdso" not in line:
            raise ValueError("Unsupported ldd output: " + line)
    if not dependencies:
        raise ValueError("Expected a dynamically linked ELF from ordinary upstream make")
    return dependencies


def launcher(name: str, loader: str) -> bytes:
    # Positional arguments, including spaces and Cyrillic paths, pass unchanged.
    # The absolute /bin/sh interpreter is an explicit OS dependency, not a
    # claimed package-pinned interpreter. All actual Kaiju ELF/libs are pinned.
    return ("#!/bin/sh\n"
            "unset LD_PRELOAD LD_LIBRARY_PATH LD_AUDIT GLIBC_TUNABLES\n"
            "METAPOOL_ENGINE_DIR=$(CDPATH= cd -- \"$(dirname -- \"$0\")/..\" && pwd) || exit 126\n"
            f"exec \"$METAPOOL_ENGINE_DIR/runtime/{loader}\" --library-path \"$METAPOOL_ENGINE_DIR/runtime\" "
            f"\"$METAPOOL_ENGINE_DIR/libexec/{name}\" \"$@\"\n").encode("utf-8")


def publish_new_package(source: Path, destination: Path) -> None:
    """Linux atomic no-replace rename, including a concurrently created path."""
    library = ctypes.CDLL(None, use_errno=True)
    try:
        rename = library.renameat2
    except AttributeError as error:
        raise RuntimeError("Linux glibc renameat2 is required for immutable publication") from error
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    # AT_FDCWD=-100, RENAME_NOREPLACE=1. Fail closed if the filesystem lacks
    # this feature; no plain rename fallback may overwrite another package.
    if rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(destination))


def source_archive(tree: Path, names: list[str], destination: Path) -> None:
    """Preserve the exact corresponding build inputs without compiled objects."""
    with destination.open("wb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as compressed:
            with tarfile.open(fileobj=compressed, mode="w|") as archive:
                for name in sorted(names):
                    data = (tree / name).read_bytes()
                    info = tarfile.TarInfo("kaiju-source/" + name)
                    info.size, info.mode, info.mtime = len(data), 0o644, 0
                    archive.addfile(info, io.BytesIO(data))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--variant", choices=tuple(VARIANTS), default="upstream")
    parser.add_argument("--build-id", type=build_id,
                        help="New immutable engine-folder ID; default includes variant/compiler major")
    parser.add_argument("--jobs", type=int, default=2, help="GNU make workers (1–16)")
    parser.add_argument("--output-root", type=Path, default=ROOT / "engines/kaiju",
                        help="Engine registry receiving the NEW package (never overwritten)")
    parser.add_argument("--work-root", type=Path, default=ROOT / "work/linux-builds",
                        help="Build work folder; native Linux paths allow atomic publication")
    args = parser.parse_args()
    if not 1 <= args.jobs <= 16:
        parser.error("--jobs must be between 1 and 16")
    if sys.platform != "linux" or platform.machine() != "x86_64" or struct.calcsize("l") != 8 or sys.byteorder != "little":
        raise RuntimeError("This builder requires Linux x86_64 with little-endian LP64")
    if sys.version_info < (3, 10):
        raise RuntimeError("Python 3.10+ is required")
    for command in ("gcc", "g++", "make", "git", "ldd"):
        if shutil.which(command) is None:
            raise RuntimeError("Missing Linux dependency: " + command + "; install build-essential zlib1g-dev git python3")
    lock = verify_source()
    env = {key: value for key, value in os.environ.items() if not key.startswith("LD_")}
    env.update(LC_ALL="C", LANG="C")
    compiler_version = subprocess.check_output(["gcc", "-dumpfullversion"], env=env, text=True).strip()
    selected_id = args.build_id or f"{lock['version']}-{args.variant}-linux-gcc{compiler_version.split('.')[0]}"
    target = args.output_root.resolve() / selected_id
    if target.exists():
        raise FileExistsError("Never overwrite an existing versioned engine: " + str(target))
    work = args.work_root.resolve() / (selected_id + "-" + uuid.uuid4().hex[:12])
    work.mkdir(parents=True, exist_ok=False)
    tree, staging = work / "source", work / "package"
    commands = []
    try:
        source_hashes = copy_source(lock, tree)
        patchset = VARIANTS[args.variant]
        metadata = apply_patchset(patchset, tree, commands, env) if patchset else None
        source_hashes.update({name: hashes["patched_sha256"] for name, hashes in (metadata or {}).get("source_files", {}).items()})
        source_hashes.update({"metapool-patches/" + name: digest for name, digest in (metadata or {}).get("added_files", {}).items()})
        # Build the BWT prerequisite first: upstream forwards MAKECMDGOALS
        # from the outer make to bwt/, which does not define target kaiju.
        # Only the four supported tools belong to this package. In particular,
        # observer/frontier symbols are declared by kaiju.cpp; building the
        # unrelated kaiju-multi target with patched ConsumerThread would fail.
        # Both calls use unchanged upstream GNU make rules and flags.
        run(["make", "-C", "bwt", "-j", str(args.jobs), "all"],
            cwd=tree / "src", commands=commands, env=env)
        run(["make", "-f", "makefile", "-j", str(args.jobs), "kaiju", "kaiju-mergeOutputs"],
            cwd=tree / "src", commands=commands, env=env)
        targets = dict(TARGETS)
        elf_inputs = {name: tree / relative for name, relative in ELF_INPUTS.items()}
        if args.variant in FRONTIER:
            output = tree / "bin/kaiju-frontier"
            output.parent.mkdir(parents=True, exist_ok=True)
            run(["g++", "-O3", "-DNDEBUG", "-D_GNU_SOURCE", "-pthread", "-std=c++11", "-I.",
                 "-I./include", "-I./include/ncbi-blast+",
                 str(tree / "metapool-patches" / FRONTIER[args.variant][0]),
                 "bwt/bwt.o", "bwt/compactfmi.o", "bwt/sequence.o", "bwt/suffixArray.o",
                 "-lpthread", "-lz", "-lm", "-o", str(output)],
                cwd=tree / "src", commands=commands, env=env)
            targets["frontier"] = "kaiju-frontier"
            elf_inputs["kaiju-frontier"] = output
        for directory in ("bin", "libexec", "runtime"):
            (staging / directory).mkdir(parents=True, exist_ok=True)
        dependencies = {}
        for name in targets.values():
            elf = elf_inputs[name]
            if elf.read_bytes()[:4] != b"\x7fELF":
                raise ValueError("GNU make did not produce an ELF: " + name)
            details = run(["ldd", str(elf)], cwd=tree, commands=commands, env=env)
            for library, path in parse_ldd(details.stdout).items():
                if library in dependencies and dependencies[library] != path:
                    raise ValueError("Conflicting loader libraries: " + library)
                dependencies[library] = path
            shutil.copy2(elf, staging / "libexec" / name)
        loaders = [name for name in dependencies if name.startswith("ld-linux-x86-64")]
        if len(loaders) != 1:
            raise ValueError("Expected exactly one x86_64 glibc dynamic loader")
        for name, path in dependencies.items():
            shutil.copy2(path, staging / "runtime" / name)
        for name in targets.values():
            path = staging / "bin" / name
            path.write_bytes(launcher(name, loaders[0]))
            path.chmod(0o755)
        cli = run([str(staging / "bin/kaiju"), "-h"], cwd=staging,
                  commands=commands, env=env, check=False)
        cli_observation = {"kaiju": {"argv": ["bin/kaiju", "-h"], "returncode": cli.returncode,
                                     "stdout": cli.stdout, "stderr": cli.stderr}}
        if args.variant in FRONTIER:
            worker = run([str(staging / "bin/kaiju-frontier"), "--protocol"], cwd=staging,
                         commands=commands, env=env)
            cli_observation["frontier"] = {"argv": ["bin/kaiju-frontier", "--protocol"],
                                            "returncode": worker.returncode, "stdout": worker.stdout,
                                            "stderr": worker.stderr}
        write_json(staging / "runtime/cli-observation.json", cli_observation)
        shutil.copy2(tree / "LICENSE", staging / "LICENSE")
        if metadata:
            write_json(staging / "patch-manifest.json", metadata)
            shutil.copy2(ROOT / "patches/kaiju" / (patchset + ".patch"), staging / "runtime/patchset.patch")
        source_archive(tree, list(source_hashes), staging / "runtime/source.tar.gz")
        toolchain = {}
        for command in ("gcc", "g++", "make", "git", "ldd"):
            toolchain[command] = run([command, "--version"], cwd=work, commands=commands, env=env).stdout.splitlines()[0]
        if shutil.which("dpkg-query"):
            result = run(["dpkg-query", "-W", "-f=${Package}\t${Version}\n", "gcc", "g++", "make", "git", "python3",
                          "zlib1g", "zlib1g-dev", "libc6", "libc6-dev", "libstdc++6", "libgcc-s1"],
                         cwd=work, commands=commands, env=env)
            toolchain["os_packages"] = result.stdout.splitlines()
        runtime = {name: {"source_path": str(path), "sha256": sha256_file(path)} for name, path in dependencies.items()}
        write_json(staging / "runtime/runtime-provenance.json", runtime)
        write_json(staging / "runtime/source-manifest.json", {"upstream_commit": lock["commit"], "files_sha256_lf": source_hashes})
        write_json(staging / "build-commands.json", commands)
        manifest = {
            "schema_version": 1, "engine_name": "kaiju", "upstream_version": lock["version"], "upstream_tag": lock["tag"],
            "upstream_commit": lock["commit"], "build_id": selected_id, "build_kind": "patched" if metadata else "upstream",
            "patchset": patchset, "platform": "linux", "architecture": "x86_64", "compiler": toolchain["g++"],
            "toolchain": toolchain, "adapter_protocol": "kaiju-dna-v1", "index_format": kaiju_pins.INDEX_FORMAT,
            "executables": {role: {"path": "bin/" + name, "sha256": sha256_file(staging / "bin" / name)} for role, name in targets.items()},
            "runtime_files": {}, "capabilities": (([metadata["protocol"]] if "protocol" in metadata else metadata["protocols"]) if metadata else []),
            "os_dependencies": ["Linux kernel", "/bin/sh", "dirname", "pwd"], "runtime_loading": "pinned-glibc-loader-and-library-path",
            "source_archive": "runtime/source.tar.gz", "verified_profiles": [], "equivalence_certified": False,
            "index_portability_certified": False, "equivalence_report": "../../../docs/equivalence_report.md",
        }
        artifacts = [staging / "LICENSE", staging / "build-commands.json", *sorted((staging / "runtime").iterdir()), *sorted((staging / "libexec").iterdir())]
        if metadata:
            artifacts.append(staging / "patch-manifest.json")
        for path in artifacts:
            relative = path.relative_to(staging).as_posix()
            manifest["runtime_files"][relative] = {"path": relative, "sha256": sha256_file(path)}
        write_json(staging / "engine.json", manifest)
        # Pin within its own temporary registry using the final build name.
        registry_root = work / "validation-registry"
        registry_root.mkdir()
        package = registry_root / selected_id
        staging.rename(package)
        engine = EngineRegistry(registry_root).pin(selected_id)
        adapter = KaijuAdapter(engine)
        checked = adapter.inspect_engine(required_mem_lengths=args.variant in MEM_LENGTHS)
        if args.variant in MEM_LENGTHS:
            for flag in ("-W", "-Q") + (("-Y",) if args.variant in MEM_SINGLE_PASS else ()):
                if not re.search(r"(?m)^\s*" + flag + r"\s+", cli.stdout + cli.stderr):
                    raise ValueError("Actual MEM v2 CLI lacks " + flag)
        if args.variant in FRONTIER:
            if not re.search(r"(?m)^\s*-P\s+", cli.stdout + cli.stderr):
                raise ValueError("Actual Greedy queue CLI lacks -P")
            if worker.stdout.strip() != FRONTIER[args.variant][1]:
                raise ValueError("Actual frontier worker protocol differs")
        # CLI evidence is retained alongside the immutable package, rather
        # than modifying already pinned build-command/runtime manifest files.
        write_json(work / "cli-check.json", checked)
        verify_source()
        engine.verify()
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            raise FileExistsError("A build with this ID appeared during compilation")
        publish_new_package(package, target)
        EngineRegistry(target.parent).pin(selected_id).verify()
        write_json(work / "result.json", {"status": "built-cli-checked", "build_id": selected_id,
                                          "package": str(target), "upstream_commit": lock["commit"],
                                          "patchset": patchset, "equivalence_certified": False})
        print("Built " + str(target), flush=True)
    except Exception as error:
        write_json(work / "failure.json", {"status": "failed", "error": str(error), "published_package": target.exists()})
        raise
    finally:
        write_json(work / "commands.json", commands)


if __name__ == "__main__":
    main()
