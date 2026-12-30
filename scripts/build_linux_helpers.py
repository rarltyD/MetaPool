"""Build the pinned Kaiju helper programs as one separate immutable package.

kaiju2table, kaiju-addTaxonNames, kaiju2krona and kaiju-multi are compiled by
unchanged upstream GNU make rules from the same verified vendor tree as the
engines (commit in source-lock.json). They post-process finished Kaiju output
(or, for kaiju-multi, serve as an ordinary upstream reference); they are not
search engines and never replace the pinned observer/frontier builds.

The package lives outside the engine registry (default
~/.local/share/metapool/tools/kaiju/<build-id>) so an installed worker's pinned
engine catalogue is untouched. Layout and loader pinning follow
build_linux_engines.py: bin/ wrappers, libexec/ ELF, runtime/ glibc loader and
libraries, source archive and SHA-256 of every file in tools.json.

Run with native Linux Python, e.g. inside WSL: python3 -B scripts/build_linux_helpers.py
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
from build_linux_engines import (build_id, copy_source, launcher, parse_ldd, publish_new_package, run,
                                 source_archive, write_json)
from verify_source import verify_source

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from metapool.engines.kaiju.registry import sha256_file
from metapool.kaiju_pins import HELPERS_TOOLS

TOOLS = ("kaiju2table", "kaiju-addTaxonNames", "kaiju2krona", "kaiju-multi")
# Database building (separate package): kaiju-convertNR filters nr like kaiju-makedb.
DB_TOOLS = ("kaiju-convertNR",)
DEFAULT_ID = HELPERS_TOOLS


def verify_package(package: Path) -> dict:
    """Re-hash every pinned file; used after publication and by callers."""
    import json
    manifest = json.loads((package / "tools.json").read_text(encoding="utf-8"))
    if manifest.get("schema_version") != 1 or manifest.get("kind") not in ("kaiju-helper-tools", "kaiju-db-tools"):
        raise ValueError("Not a MetaPool Kaiju helper package")
    listed = {}
    for group in ("executables", "runtime_files"):
        for spec in manifest[group].values():
            listed[spec["path"]] = spec["sha256"]
    actual = {path.relative_to(package).as_posix() for path in package.rglob("*") if path.is_file()}
    if actual != set(listed) | {"tools.json"}:
        raise ValueError("Helper package file set differs from tools.json")
    for relative, expected in listed.items():
        if (package / relative).is_symlink() or sha256_file(package / relative) != expected:
            raise ValueError("Helper package file changed: " + relative)
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-id", type=build_id, default=DEFAULT_ID)
    parser.add_argument("--output-root", type=Path,
                        default=Path.home() / ".local/share/metapool/tools/kaiju")
    parser.add_argument("--work-root", type=Path, default=Path.home() / "metapool-builds")
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--db-tools", action="store_true",
                        help="Build the database tools package (kaiju-convertNR) instead of the helpers")
    args = parser.parse_args()
    tools = DB_TOOLS if args.db_tools else TOOLS
    if not 1 <= args.jobs <= 16:
        parser.error("--jobs must be between 1 and 16")
    if sys.platform != "linux" or platform.machine() != "x86_64" or struct.calcsize("l") != 8:
        raise RuntimeError("This builder requires Linux x86_64 LP64")
    for command in ("gcc", "g++", "make", "ldd"):
        if shutil.which(command) is None:
            raise RuntimeError("Missing Linux dependency: " + command)
    lock = verify_source()
    target = args.output_root / args.build_id
    if target.exists():
        raise FileExistsError("Never overwrite an existing helper package: " + str(target))
    env = {key: value for key, value in os.environ.items() if not key.startswith("LD_")}
    env.update(LC_ALL="C", LANG="C")
    work = args.work_root / (args.build_id + "-" + uuid.uuid4().hex[:12])
    work.mkdir(parents=True, exist_ok=False)
    tree, staging = work / "source", work / "package"
    commands: list[dict] = []
    try:
        source_hashes = copy_source(lock, tree)
        # Same order as the engine builder: bwt objects first (MAKECMDGOALS).
        run(["make", "-C", "bwt", "-j", str(args.jobs), "all"], cwd=tree / "src", commands=commands, env=env)
        run(["make", "-f", "makefile", "-j", str(args.jobs), *tools], cwd=tree / "src", commands=commands, env=env)
        for directory in ("bin", "libexec", "runtime"):
            (staging / directory).mkdir(parents=True)
        dependencies: dict[str, Path] = {}
        for name in tools:
            elf = tree / "src" / name
            if elf.read_bytes()[:4] != b"\x7fELF":
                raise ValueError("GNU make did not produce an ELF: " + name)
            for library, path in parse_ldd(run(["ldd", str(elf)], cwd=tree, commands=commands, env=env).stdout).items():
                if dependencies.get(library, path) != path:
                    raise ValueError("Conflicting loader libraries: " + library)
                dependencies[library] = path
            shutil.copy2(elf, staging / "libexec" / name)
        loaders = [name for name in dependencies if name.startswith("ld-linux-x86-64")]
        if len(loaders) != 1:
            raise ValueError("Expected exactly one x86_64 glibc dynamic loader")
        for name, path in dependencies.items():
            shutil.copy2(path, staging / "runtime" / name)
        observations = {}
        for name in tools:
            wrapper = staging / "bin" / name
            wrapper.write_bytes(launcher(name, loaders[0]))
            wrapper.chmod(0o755)
            # Usage text proves the wrapper, loader and ELF start together.
            result = run([str(wrapper)], cwd=staging, commands=commands, env=env, check=False)
            text = result.stdout + result.stderr
            if "Usage" not in text and "usage" not in text:
                raise ValueError("Helper did not print its usage: " + name)
            observations[name] = {"returncode": result.returncode, "usage_head": text.splitlines()[:6]}
        write_json(staging / "runtime/cli-observation.json", observations)
        shutil.copy2(tree / "LICENSE", staging / "LICENSE")
        source_archive(tree, list(source_hashes), staging / "runtime/source.tar.gz")
        toolchain = {command: run([command, "--version"], cwd=work, commands=commands, env=env).stdout.splitlines()[0]
                     for command in ("gcc", "g++", "make")}
        write_json(staging / "runtime/runtime-provenance.json",
                   {name: {"source_path": str(path), "sha256": sha256_file(path)} for name, path in dependencies.items()})
        write_json(staging / "runtime/source-manifest.json",
                   {"upstream_commit": lock["commit"], "files_sha256_lf": source_hashes})
        write_json(staging / "build-commands.json", commands)
        manifest = {
            "schema_version": 1, "kind": "kaiju-db-tools" if args.db_tools else "kaiju-helper-tools",
            "build_id": args.build_id,
            "upstream_version": lock["version"], "upstream_tag": lock["tag"], "upstream_commit": lock["commit"],
            "build_kind": "upstream", "patchset": None, "platform": "linux", "architecture": "x86_64",
            "toolchain": toolchain, "runtime_loading": "pinned-glibc-loader-and-library-path",
            "os_dependencies": ["Linux kernel", "/bin/sh", "dirname", "pwd"],
            "executables": {name: {"path": "bin/" + name, "sha256": sha256_file(staging / "bin" / name)} for name in tools},
            "runtime_files": {}, "search_engine": False,
            "purpose": ("database building: nr filtering as in kaiju-makedb" if args.db_tools else
                        "post-processing of finished Kaiju output; kaiju-multi as upstream reference only"),
        }
        for path in [staging / "LICENSE", staging / "build-commands.json",
                     *sorted((staging / "runtime").iterdir()), *sorted((staging / "libexec").iterdir())]:
            relative = path.relative_to(staging).as_posix()
            manifest["runtime_files"][relative] = {"path": relative, "sha256": sha256_file(path)}
        write_json(staging / "tools.json", manifest)
        verify_package(staging)
        verify_source()
        args.output_root.mkdir(parents=True, exist_ok=True)
        publish_new_package(staging, target)
        verify_package(target)
        write_json(work / "result.json", {"status": "built", "build_id": args.build_id, "package": str(target),
                                          "tools_json_sha256": sha256_file(target / "tools.json"),
                                          "upstream_commit": lock["commit"]})
        print("Built " + str(target), flush=True)
    except Exception as error:
        write_json(work / "failure.json", {"status": "failed", "error": str(error), "published": target.exists()})
        raise
    finally:
        write_json(work / "commands.json", commands)


if __name__ == "__main__":
    main()
