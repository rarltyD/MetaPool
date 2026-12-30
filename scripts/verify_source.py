"""Verify the supplied source tree against the recorded official tag checkout."""
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from metapool.kaiju_pins import SOURCE  # noqa: E402


def verify_source():
    lock = json.loads((ROOT / "source-lock.json").read_text())
    archive = ROOT / lock["archive"]
    if hashlib.sha256(archive.read_bytes()).hexdigest() != lock["archive_sha256"]:
        raise ValueError("User source archive differs from the pinned archive")
    base = ROOT / SOURCE
    for name, digest in lock["files_sha256_lf"].items():
        file = base / name
        if not file.is_file() or hashlib.sha256(file.read_bytes().replace(b"\r\n", b"\n")).hexdigest() != digest:
            raise ValueError("Pinned source changed: " + name)
    if lock["archive_vs_checkout_content_differences"] or lock["archive_omitted_tracked_files"]:
        raise ValueError("User archive was not confirmed against complete official checkout")
    print(f"Verified {len(lock['files_sha256_lf'])} upstream files at {lock['commit']}")
    return lock


if __name__ == "__main__":
    verify_source()
