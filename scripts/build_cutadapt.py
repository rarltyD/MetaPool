"""Build the pinned cutadapt package for MetaGenus (amplicons of the 16S, the ITS and the 18S).

cutadapt is a Python program with compiled parts. Its authors' wheels, and those of the five
packages it needs, are named in vendor/cutadapt-5.2.lock.json; each is checked by SHA-256 and
unpacked into one folder. Nothing is installed, nothing is compiled and no other cutadapt or
package of the computer is looked at. Their licences come with the wheels.

Package layout: run_cutadapt.py starts it, lib/ holds the wheels' files, tools.json the SHA-256
of every file (kind "cutadapt-tools"). MetaGenus runs it as a separate process on its own Python.

Run inside WSL with native Linux Python 3.12:
  python3 -B scripts/build_cutadapt.py --sources <folder with the six wheels>
"""

from __future__ import annotations

import argparse
import gzip
import json
from pathlib import Path
import platform
import subprocess
import sys
import uuid
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))  # -P, -I and PYTHONSAFEPATH (launch-python) leave it out
from build_linux_engines import build_id, publish_new_package, write_json

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from metapool.engines.kaiju.registry import sha256_file  # noqa: E402
from metapool.results.kaiju_outputs import PinnedPackage  # noqa: E402

KIND = "cutadapt-tools"
LOCK = ROOT / "vendor/cutadapt-5.2.lock.json"
DEFAULT_ID = "cutadapt-5.2-cp312-linux-v1"
START = '''"""Starts cutadapt {version} from lib/ beside this file: python3.12 -I run_cutadapt.py --version"""
from pathlib import Path
import sys

sys.dont_write_bytecode = True  # the package stays as it was pinned
sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
sys.argv[0] = "cutadapt"
from cutadapt.cli import main_cli  # noqa: E402

if __name__ == "__main__":
    sys.exit(main_cli())
'''


def unpack(wheel: Path, target: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        for member in archive.infolist():
            path = Path(member.filename)
            if path.is_absolute() or ".." in path.parts or "\\" in member.filename:
                raise ValueError(f"{wheel.name} holds an unsafe path: {member.filename}")
            if not member.is_dir() and (target / path).exists():
                raise ValueError(f"Two wheels hold {member.filename}")
        archive.extractall(target)


def check_answers(command: list[str], work: Path) -> None:
    """Both primers off a read, the second only where the read reaches it; a pair without one is left out."""
    insert, forward, reverse = "ACGTTGCATTGACCAGTAGG", "GTGCCAGC", "GGATTAGA"
    answers = {"a": forward + insert + reverse + "TTTT", "b": forward + insert, "c": "TTTTTTTT" + insert}
    records = "".join(f"@{name}\n{read}\n+\n{'I' * len(read)}\n" for name, read in answers.items())
    (work / "reads.fq").write_text(records, encoding="ascii")
    with gzip.open(work / "reads.fq.gz", "wt", encoding="ascii") as out:
        out.write(records)
    wanted = "".join(f"@{name}\n{insert}\n+\n{'I' * len(insert)}\n" for name in "ab")
    for name in ("reads.fq", "reads.fq.gz"):
        said = subprocess.run([*command, "-a", f"^{forward}...{reverse}", "--discard-untrimmed", "--quiet", name],
                              cwd=work, capture_output=True, text=True, check=True)
        if said.stdout != wanted:
            raise ValueError(f"cutadapt did not cut {name} as expected:\n{said.stdout}{said.stderr}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sources", type=Path, required=True, help="folder with the wheels of the lock")
    parser.add_argument("--build-id", type=build_id, default=DEFAULT_ID)
    parser.add_argument("--output-root", type=Path, default=Path.home() / ".local/share/metapool/tools/cutadapt")
    parser.add_argument("--work-root", type=Path, default=Path.home() / "metapool-builds")
    args = parser.parse_args()
    if sys.platform != "linux" or platform.machine() != "x86_64" or sys.version_info[:2] != (3, 12):
        raise RuntimeError("This builder requires Linux x86_64 and Python 3.12, which the wheels are for")
    lock = json.loads(LOCK.read_text(encoding="utf-8"))
    target = args.output_root / args.build_id
    if target.exists():
        raise FileExistsError("Never overwrite an existing tools package: " + str(target))
    work = args.work_root / (args.build_id + "-" + uuid.uuid4().hex[:12])
    staging = work / "package"
    (staging / "lib").mkdir(parents=True)
    for name, pin in lock["wheels"].items():
        if sha256_file(args.sources / name) != pin["sha256"]:
            raise ValueError(f"{args.sources / name} is not the pinned wheel (SHA-256 differs)")
        unpack(args.sources / name, staging / "lib")
    (staging / "run_cutadapt.py").write_text(START.format(version=lock["version"]), encoding="ascii")
    command = [sys.executable, "-I", str(staging / "run_cutadapt.py")]
    version = subprocess.run([*command, "--version"], capture_output=True, text=True, check=True).stdout.strip()
    if version != lock["version"]:
        raise ValueError("Unexpected cutadapt version: " + version)
    check_answers(command, work)
    write_json(staging / "tools.json", {
        "schema_version": 1, "kind": KIND, "build_id": args.build_id, "version": lock["version"],
        "start": "run_cutadapt.py", "python": lock["python"], "license": lock["license"], "wheels": lock["wheels"],
        "files": {path.relative_to(staging).as_posix(): sha256_file(path)
                  for path in sorted(staging.rglob("*")) if path.is_file()}})
    package = PinnedPackage(staging, "tools.json", sha256_file(staging / "tools.json"), KIND)
    files = package.verify()["files"]
    args.output_root.mkdir(parents=True, exist_ok=True)
    publish_new_package(staging, target)
    PinnedPackage(target, "tools.json", package.manifest_sha256, KIND).verify()
    result = {"status": "built", "package": str(target), "tools_json_sha256": package.manifest_sha256,
              "files": len(files), "package_bytes": sum(path.stat().st_size for path in target.rglob("*") if path.is_file())}
    write_json(work / "result.json", result)
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
