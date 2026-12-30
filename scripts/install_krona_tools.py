"""Install the pinned, unmodified KronaTools 2.8.1 subset for offline charts.

Only the files needed by ``ImportText.pl`` to write a standalone chart are
extracted from vendor/krona-2.8.1/KronaTools-2.8.1.tar (SHA-256 from
krona-lock.json): the script, lib/KronaTools.pm, src/krona-2.0.js, the four
embedded image URIs and the licence/readme. install.pl, taxonomy downloads and
accession scripts are not installed or run. System perl (core modules only)
is an explicit OS dependency recorded in krona.json.

Run with native Linux Python, e.g. in WSL: python3 -B scripts/install_krona_tools.py
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_linux_engines import build_id, publish_new_package, write_json

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "vendor/krona-2.8.1"
PREFIX = "KronaTools-2.8.1/"
FILES = ("LICENSE.txt", "README.txt", "lib/KronaTools.pm", "scripts/ImportText.pl", "src/krona-2.0.js",
         "img/hidden.uri", "img/loading.uri", "img/favicon.uri", "img/logo-med.uri")
DEFAULT_ID = "2.8.1-metapool-v1"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def verify_package(package: Path) -> dict:
    manifest = json.loads((package / "krona.json").read_text(encoding="utf-8"))
    if manifest.get("schema_version") != 1 or manifest.get("kind") != "krona-tools":
        raise ValueError("Not a MetaPool Krona package")
    actual = {path.relative_to(package).as_posix() for path in package.rglob("*") if path.is_file()}
    if actual != set(manifest["files"]) | {"krona.json"}:
        raise ValueError("Krona package file set differs from krona.json")
    for relative, expected in manifest["files"].items():
        if (package / relative).is_symlink() or sha256(package / relative) != expected:
            raise ValueError("Krona package file changed: " + relative)
    return manifest


def standalone_problems(html: str) -> list[str]:
    """A chart must not need the network: no external script, style or image."""
    problems = []
    lowered = html.lower()
    # Hyperlinks (<a href="http…">) are fine; loaded resources are not.
    for pattern in (r"<script[^>]*\ssrc\s*=", r"<link[^>]*\shref\s*=\s*[\"']?(https?:)?//",
                    r"\ssrc\s*=\s*[\"']?(https?:)?//", r"url\(\s*[\"']?(https?:)?//"):
        if re.search(pattern, lowered):
            problems.append("external resource: " + pattern)
    if "<krona" not in lowered or "data:image" not in lowered:
        problems.append("embedded chart data or images missing")
    return problems


def chart(package: Path, krona_text: Path, html: Path, *, name: str = "all") -> subprocess.CompletedProcess:
    """ImportText.pl with explicit argv; dataset names are fixed by the caller."""
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "LANG": "C"}
    return subprocess.run(["/usr/bin/perl", str(package / "scripts/ImportText.pl"), "-o", str(html), "-n", name,
                           str(krona_text)], capture_output=True, text=True, timeout=600, env=env)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-id", type=build_id, default=DEFAULT_ID)
    parser.add_argument("--output-root", type=Path, default=Path.home() / ".local/share/metapool/tools/krona")
    parser.add_argument("--work-root", type=Path, default=Path.home() / "metapool-builds")
    args = parser.parse_args()
    lock = json.loads((VENDOR / "krona-lock.json").read_text(encoding="utf-8"))
    archive = VENDOR / lock["archive"]
    if archive.stat().st_size != lock["archive_size_bytes"] or sha256(archive) != lock["archive_sha256"]:
        raise ValueError("KronaTools archive differs from krona-lock.json")
    target = args.output_root / args.build_id
    if target.exists():
        raise FileExistsError("Never overwrite an existing Krona package: " + str(target))
    work = args.work_root / ("krona-" + args.build_id + "-" + uuid.uuid4().hex[:12])
    staging = work / "package"
    staging.mkdir(parents=True)
    wanted = {PREFIX + name: name for name in FILES}
    with tarfile.open(archive) as tar:
        members = {member.name: member for member in tar.getmembers()}
        for member_name, relative in wanted.items():
            member = members.get(member_name)
            if member is None or not member.isfile():
                raise ValueError("Archive lacks a regular file: " + member_name)
            destination = staging / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(member) as source:
                destination.write_bytes(source.read())
    for relative, blob in lock["git_blob_sha1_crosscheck"]["files"].items():
        data = (staging / relative).read_bytes()
        if hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() != blob:
            raise ValueError("Extracted file differs from the git tag: " + relative)
    perl = subprocess.run(["/usr/bin/perl", "-e", "print $^V"], capture_output=True, text=True, timeout=30)
    manifest = {"schema_version": 1, "kind": "krona-tools", "build_id": args.build_id, "name": "KronaTools",
                "version": lock["version"], "tag": lock["tag"], "archive_sha256": lock["archive_sha256"],
                "modified": False, "entry_point": "scripts/ImportText.pl",
                "os_dependencies": {"perl": "/usr/bin/perl " + perl.stdout.strip()},
                "files": {name: sha256(staging / name) for name in FILES}}
    write_json(staging / "krona.json", manifest)
    verify_package(staging)
    # Smoke chart: two lineages, then prove the result is self-contained.
    with tempfile.TemporaryDirectory(dir=work) as temporary:
        text, html = Path(temporary) / "smoke.krona", Path(temporary) / "smoke.html"
        text.write_text("5\tBacteria\tP1\n2\tViruses\n1\tUnclassified\n", encoding="utf-8")
        result = chart(staging, text, html)
        if result.returncode or not html.is_file():
            raise RuntimeError("ImportText.pl smoke chart failed: " + result.stderr)
        problems = standalone_problems(html.read_text(encoding="utf-8"))
        if problems:
            raise RuntimeError("Smoke chart is not standalone: " + "; ".join(problems))
        smoke = {"returncode": result.returncode, "html_bytes": html.stat().st_size, "standalone": True}
    args.output_root.mkdir(parents=True, exist_ok=True)
    publish_new_package(staging, target)
    verify_package(target)
    write_json(work / "result.json", {"status": "installed", "package": str(target), "smoke": smoke,
                                      "krona_json_sha256": sha256(target / "krona.json")})
    print(json.dumps({"installed": str(target), "smoke": smoke, "perl": manifest["os_dependencies"]["perl"]}))


if __name__ == "__main__":
    main()
