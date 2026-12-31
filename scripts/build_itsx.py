"""Build the pinned ITSx package for MetaGenus (fungal ITS amplicons).

ITSx finds where the 18S, 5.8S and 28S genes end and begin beside the ITS region, and cuts them off. It is a Perl script
with profile models of those ends, and it runs hmmsearch of HMMER. Both release archives are named in vendor/
(itsx-1.1.3.lock.json, hmmer-3.4.lock.json) and checked by SHA-256. ITSx's script and models go into the package as they
are; hmmsearch is built with HMMER's own configure and Makefiles (plain SSE2, so one package runs on any x86_64 PC),
without symbols. Perl is the system's, as for Krona; ITSx asks only List::Util of it.

What MetaGenus runs is run_itsx.py of this package (native/itsx/run_itsx.py): it says at its head what it does around ITSx. The rest
of the package's own are small shell scripts:
- bin/itsx: starts ITSx so that it finds what is in this package and nothing of the user's shell; Perl's order of keys is
  fixed. ITSx ends with exit code 0 also when it gives up, so this script looks for the line that it writes last.
- path/hmmsearch: what ITSx finds under this name. hmmsearch multiplies its P-values by the number of sequences in the
  file, so ITSx finds one and the same sequence in a short file and loses it in a long one. It is told a number instead,
  the one of `itsx -Z`. It prints no alignments either: ITSx does not read them, and they are half of its answer.
- path/which, path/hmmpress, path/hmmscan: ITSx asks `which` whether HMMER is there; some systems have no `which`.

Package layout: run_itsx.py, bin/, path/, itsx/ (script, models, license), libexec/ (the ELF), runtime/ (glibc loader and libraries),
the licenses, and tools.json with the SHA-256 of every file (kind "itsx-tools").

Run inside WSL with native Linux Python:
  python3 -B scripts/build_itsx.py --sources <folder with both archives>
"""

from __future__ import annotations

import argparse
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
from build_vsearch import BUILD_VARIABLES, loaded_libraries

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from metapool.engines.kaiju.registry import sha256_file  # noqa: E402
from metapool.results.kaiju_outputs import PinnedPackage  # noqa: E402

KIND = "itsx-tools"
LOCKS = {name: ROOT / "vendor" / name for name in ("itsx-1.1.3.lock.json", "hmmer-3.4.lock.json")}
DEFAULT_ID = "itsx-1.1.3-hmmer-3.4-linux-ubuntu24-v1"
PROGRAM = "hmmsearch"
OURS = ROOT / "native/itsx/run_itsx.py"
LICENCES = {"LICENSE-HMMER.txt": "LICENSE", "LICENSE-Easel.txt": "easel/LICENSE", "LICENSE-libdivsufsort.txt": "libdivsufsort/COPYING"}

ITSX = r"""#!/bin/sh
# ITSx as MetaGenus runs it:  itsx -Z <number> <ITSx's own options>
# The number is how many sequences hmmsearch is told there are, whatever the file holds: see path/hmmsearch.
case $1 in
  -Z) ITSX_Z=$2 && shift 2 ;;
  *) echo "itsx: the first option is -Z and a number of sequences" >&2; exit 2 ;;
esac
case $ITSX_Z in ''|*[!0-9]*) echo "itsx: -Z is a whole number" >&2; exit 2 ;; esac
unset LD_PRELOAD LD_LIBRARY_PATH LD_AUDIT GLIBC_TUNABLES PERL5LIB PERL5OPT PERLLIB PERLIO PERL_UNICODE
here=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd) || exit 126
PATH=$here/path:/usr/bin:/bin LC_ALL=C PERL_HASH_SEED=0 PERL_PERTURB_KEYS=0
export ITSX_Z PATH LC_ALL PERL_HASH_SEED PERL_PERTURB_KEYS
# A colon in the name of a folder ends it in PATH: the hmmsearch of the system would be found, or none.
if [ "$(command -v hmmsearch)" != "$here/path/hmmsearch" ]; then
  echo "itsx: ITSx would not find the hmmsearch of its package in $here" >&2
  exit 126
fi
out=ITSx_out before=
for word do
  if [ "$before" = -o ]; then out=$word; fi
  before=$word
done
rm -f -- "$out.summary.txt"
/usr/bin/perl "$here/itsx/ITSx" "$@" || exit
grep -q '^ITSx run finished' "$out.summary.txt" 2>/dev/null && exit
echo "itsx: ITSx did not finish" >&2
exit 1
"""
HMMSEARCH = r"""#!/bin/sh
# What ITSx finds under this name. E-values are counted for so many sequences as `itsx -Z` says, not for those in the
# file: one sequence has one answer, whatever stands beside it. The alignments, which ITSx does not read, are not printed.
"$(dirname -- "$0")/../bin/hmmsearch" --noali -Z "${ITSX_Z:?}" --domZ "$ITSX_Z" "$@"
code=$?
if [ $code -eq 137 ]; then echo "hmmsearch was killed" >&2; fi
exit $code
"""
WHICH = r"""#!/bin/sh
# ITSx asks `which` whether HMMER is there, and some systems have no `which`.
command -v "$1"
"""
ONLY_ASKED_FOR = r"""#!/bin/sh
echo "ITSx only asks whether {name} is there: its models are searched by hmmsearch as they are" >&2
exit 1
"""


def script(path: Path, text: str) -> None:
    path.write_bytes(text.encode("ascii"))
    path.chmod(0o755)


def answers(folder: Path, name: str) -> dict[str, list[str]]:
    """The FASTA files ITSx left, for the package's own check."""
    return {region: [line for line in (folder / f"{name}.{region}.fasta").read_text(encoding="ascii").splitlines()]
            for region in ("ITS1", "ITS2")}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sources", type=Path, required=True, help="folder with the two release archives of the locks")
    parser.add_argument("--build-id", type=build_id, default=DEFAULT_ID)
    parser.add_argument("--output-root", type=Path, default=Path.home() / ".local/share/metapool/tools/itsx")
    parser.add_argument("--work-root", type=Path, default=Path.home() / "metapool-builds")
    parser.add_argument("--jobs", type=int, default=max(1, min(8, os.cpu_count() or 1)))
    args = parser.parse_args()
    if sys.platform != "linux" or platform.machine() != "x86_64" or struct.calcsize("l") != 8:
        raise RuntimeError("This builder requires Linux x86_64 LP64")
    for command in ("gcc", "make", "ldd", "/usr/bin/perl"):
        if shutil.which(command) is None:
            raise RuntimeError("Missing Linux dependency: " + command)
    locks = [json.loads(path.read_text(encoding="utf-8")) for path in LOCKS.values()]
    archives = [args.sources / lock["archive"] for lock in locks]
    for lock, archive in zip(locks, archives):
        if sha256_file(archive) != lock["sha256"]:
            raise ValueError(f"{archive} is not the pinned release of {lock['name']} {lock['version']} (SHA-256 differs)")
    target = args.output_root / args.build_id
    if target.exists():
        raise FileExistsError("Never overwrite an existing tools package: " + str(target))
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("LD_", "PERL")) and key not in BUILD_VARIABLES}
    env.update(LC_ALL="C", LANG="C")
    work = args.work_root / (args.build_id + "-" + uuid.uuid4().hex[:12])
    work.mkdir(parents=True, exist_ok=False)
    commands: list[dict] = []
    itsx, tree = (unpack(archive, work, lock["top_folder"]) for archive, lock in zip(archives, locks))
    if f'$app_version   = "{locks[0]["version"]}";' not in (itsx / "ITSx").read_text(encoding="utf-8", errors="replace"):
        raise ValueError("The archive of ITSx names another version")
    settings = ["LDFLAGS=-s"]
    run(["./configure", *settings], cwd=tree, commands=commands, env=env)
    run(["make", "-j", str(args.jobs)], cwd=tree, commands=commands, env=env)
    for lock, archive in zip(locks, archives):
        if sha256_file(archive) != lock["sha256"]:
            raise ValueError("A source archive changed during the build")
    built = tree / "src" / PROGRAM
    if not built.is_file() or built.read_bytes()[:4] != b"\x7fELF":
        raise ValueError("GNU make did not produce an ELF: " + PROGRAM)

    staging = work / "package"
    for directory in ("bin", "path", "libexec", "runtime", "itsx/models"):
        (staging / directory).mkdir(parents=True)
    shutil.copy2(built, staging / "libexec" / PROGRAM)
    dependencies = parse_ldd(run(["ldd", str(built)], cwd=tree, commands=commands, env=env).stdout)
    for name, path in dependencies.items():
        shutil.copy2(path, staging / "runtime" / name)
    loaders = [name for name in dependencies if name.startswith("ld-linux-x86-64")]
    if len(loaders) != 1:
        raise ValueError("Expected exactly one x86_64 glibc dynamic loader")
    script(staging / "bin" / PROGRAM, launcher(PROGRAM, loaders[0]).decode("ascii"))
    script(staging / "bin/itsx", ITSX)
    script(staging / "path" / PROGRAM, HMMSEARCH)
    script(staging / "path/which", WHICH)
    script(staging / "run_itsx.py", OURS.read_text(encoding="ascii"))
    for name in ("hmmpress", "hmmscan"):
        script(staging / "path" / name, ONLY_ASKED_FOR.replace("{name}", name))
    for name in ("ITSx", "README.txt", "license.txt"):
        shutil.copy2(itsx / name, staging / "itsx" / name)
    models = sorted(path for path in (itsx / "ITSx_db/HMMs").glob("*.hmm") if not path.name.startswith("._"))
    counts = {}
    for path in models:
        shutil.copy2(path, staging / "itsx/models" / path.name)
        counts[path.stem] = len(re.findall(rb"^//", path.read_bytes(), re.M))
    if counts.get("F") != 538 or sum(counts.values()) != 1545:
        raise ValueError(f"ITSx's models are not those that are known: {counts}")
    for name, source in LICENCES.items():
        shutil.copy2(tree / source, staging / name)

    said = run([str(staging / "bin" / PROGRAM), "-h"], cwd=staging, commands=commands, env=env).stdout
    if f"# HMMER {locks[1]['version']} " not in said:
        raise ValueError("Unexpected HMMER version: " + repr(said[:200]))
    # The loader itself, not the wrapper: the shell's own libraries would be in the answer.
    own = loaded_libraries(run([str(staging / "runtime" / loaders[0]), "--library-path", str(staging / "runtime"),
                                str(staging / "libexec" / PROGRAM), "-h"], cwd=staging, commands=commands,
                               env={**env, "LD_DEBUG": "libs"}).stderr)
    foreign = {name: str(path) for name, path in own.items() if path.parent != staging / "runtime"}
    if foreign:
        raise ValueError(f"The package loads libraries that are not its own: {foreign}")

    # ITSx's own example, from a folder with a blank in its name and beside a shell that would mislead it.
    trial = work / "a trial"
    trial.mkdir()
    shutil.copy2(itsx / "test.fasta", trial / "in.fa")
    os.symlink(staging / "itsx/models", trial / "models")
    usual = ["-Z", "10000", "-i", "in.fa", "-p", "models", "-t", "F", "--cpu", "1", "--preserve", "T", "--graphical", "F"]
    misleading = {**env, "PERL5LIB": "/nowhere", "PERL_HASH_SEED": "7", "PATH": "/usr/bin:/bin"}
    for name, settings_of_shell in (("one", env), ("two", misleading)):
        run([str(staging / "bin/itsx"), *usual, "-o", name], cwd=trial, commands=commands, env=settings_of_shell)
    found = answers(trial, "one")
    if answers(trial, "two") != found or any(sum(line.startswith(">") for line in lines) < 40 for lines in found.values()):
        raise ValueError("ITSx did not find its own example: " + repr({name: len(lines) for name, lines in found.items()}))
    refused = run([str(staging / "bin/itsx"), "-Z", "10000", "-i", "in.fa", "-p", "nowhere", "-o", "three"], cwd=trial, commands=commands,
                  env=env, check=False)
    if refused.returncode != 1 or "FATAL ERROR" not in refused.stderr:
        raise ValueError("A run of ITSx that gave up is not told from one that finished")

    # A hmmsearch that is killed (no memory) leaves the beginning of an answer: ITSx must not go on with it.
    spoiled = trial / "spoiled"
    shutil.copytree(staging, spoiled)
    script(spoiled / "bin" / PROGRAM, f'#!/bin/sh\n"{staging}/bin/{PROGRAM}" "$@" | head -n 400\nkill -9 $$\n')
    refused = run([str(spoiled / "bin/itsx"), *usual, "-o", "four"], cwd=trial, commands=commands, env=env, check=False)
    if refused.returncode == 0:
        raise ValueError("A run of ITSx whose hmmsearch was killed is not told from one that finished")

    os.symlink(staging, trial / "a:colon")
    refused = run([str(trial / "a:colon/bin/itsx"), *usual, "-o", "five"], cwd=trial, commands=commands, env=env, check=False)
    if refused.returncode != 126 or "would not find the hmmsearch of its package" not in refused.stderr:
        raise ValueError("ITSx is started in a folder where it does not find the hmmsearch of its package")

    # run_itsx.py gives the answers of ITSx itself, a sequence at a time or all at once.
    run([str(staging / "bin/itsx"), *usual, "--complement", "F", "--only_full", "T", "-o", "whole"], cwd=trial, commands=commands, env=env)
    wanted = answers(trial, "whole")
    for region, threads, part in (("ITS1", 1, 2000), ("ITS1", 3, 7), ("ITS2", 1, 2000), ("ITS2", 3, 7)):
        name = f"{region}.{part}.fa"
        run([sys.executable, "-I", "-B", str(staging / "run_itsx.py"), "--region", region, "--threads", str(threads), "--part", str(part), "in.fa", name],
            cwd=trial, commands=commands, env=env)
        if (trial / name).read_text(encoding="ascii").upper().splitlines() != [line.upper() for line in wanted[region]] or len(wanted[region]) < 20:
            raise ValueError(f"run_itsx.py and ITSx do not agree on {region}")
    refused = run([sys.executable, "-I", "-B", str(spoiled / "run_itsx.py"), "--region", "ITS1", "in.fa", "spoiled.fa"], cwd=trial, commands=commands,
                  env=env, check=False)
    if refused.returncode != 137 or "Linux ended ITSx" not in refused.stderr or (trial / "spoiled.fa").exists():
        raise ValueError("run_itsx.py does not tell that hmmsearch was killed: " + repr(refused.stderr[-300:]))
    script(spoiled / "bin" / PROGRAM, '#!/bin/sh\necho "Error: it does not work" >&2\nexit 1\n')
    refused = run([sys.executable, "-I", "-B", str(spoiled / "run_itsx.py"), "--region", "ITS1", "in.fa", "spoiled.fa"], cwd=trial, commands=commands,
                  env=env, check=False)
    if refused.returncode != 1 or "ITSx failed" not in refused.stderr or "it does not work" not in refused.stderr or (trial / "spoiled.fa").exists():
        raise ValueError("run_itsx.py does not tell that ITSx failed: " + repr(refused.stderr[-300:]))

    toolchain = run(["gcc", "--version"], cwd=work, commands=commands, env=env).stdout.splitlines()[0]
    write_json(staging / "build-commands.json", commands)
    files = {path.relative_to(staging).as_posix(): sha256_file(path)
             for path in sorted(staging.rglob("*")) if path.is_file()}
    write_json(staging / "tools.json", {
        "schema_version": 1, "kind": KIND, "build_id": args.build_id, "version": locks[0]["version"], "hmmer_version": locks[1]["version"],
        "executables": {"run_itsx": "run_itsx.py", "itsx": "bin/itsx", PROGRAM: f"bin/{PROGRAM}"}, "models": counts,
        "sources": [{key: lock[key] for key in ("name", "version", "url", "sha256", "license")} for lock in locks],
        "configure_settings": settings, "toolchain": toolchain, "platform": "linux", "architecture": "x86_64",
        "runtime_loading": "pinned-glibc-loader-and-library-path; the system's /bin/sh and /usr/bin/perl", "files": files})
    package = PinnedPackage(staging, "tools.json", sha256_file(staging / "tools.json"), KIND)
    package.verify()
    args.output_root.mkdir(parents=True, exist_ok=True)
    publish_new_package(staging, target)
    PinnedPackage(target, "tools.json", package.manifest_sha256, KIND).verify()
    for path in (tree, itsx, trial):
        shutil.rmtree(path)
    size = sum(path.stat().st_size for path in target.rglob("*") if path.is_file())
    result = {"status": "built", "package": str(target), "tools_json_sha256": package.manifest_sha256,
              "program_sha256": files[f"libexec/{PROGRAM}"], "program_bytes": (target / "libexec" / PROGRAM).stat().st_size,
              "package_bytes": size, "libraries": sorted(own), "toolchain": toolchain,
              "example": {name: sum(line.startswith(">") for line in lines) for name, lines in found.items()}}
    write_json(work / "result.json", result)
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
