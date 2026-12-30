"""mppack: the packed proteins of the disk-saving build in native code (native/pack/mppack.cpp).

Three steps of the build, byte for byte as the Python writes them (tests/runtime/check_native_pack.py):
- the split without part files (database/manager.split_prepared): the parts, every pack file, each part's prepared
  SHA-256; per protein about 70 MB/s against the Python's 15 (a laptop, 275,000 proteins);
- each part's FASTA written again from the pack before its index (results/packed_reference.write_part_fasta);
- the whole FASTA restored from the pack (restore_prepared_fasta).
Only the 13-bit residues (pack v2) are written and read. Without the package (an older runtime) the Python does the
same work.
"""
from __future__ import annotations

import json
from pathlib import Path
import secrets
import subprocess
import sys
from typing import Callable, Iterable

BUILD_ID = "mppack-v2-linux-ubuntu24-v2"  # v2: the taxonomy's taxids from the Python
# The SHA-256 of that build's tools.json, as the Linux packages lock records it. A build ID names one set of
# bytes, so find() checks the package against this pin and not against its own manifest; a new build of
# mppack changes both lines (tests/unit/test_native_pack.py compares them with the newest lock).
MANIFEST_SHA256 = "afc028842d7448d2a1d166117fbd4133ddfc93cfef891e3fc85c9f0e8bb8b86d"
KIND = "metapool-native-tools"
PROTOCOL = "metapool-pack-2"


class Refusal(Exception):
    """mppack refused its input: kind is PreparedFormatError or ValueError, as the Python raises them."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind, self.message = kind, message


def find(engine) -> Path | None:
    """The pinned mppack beside the pinned engine (<data>/tools/metapool/<build id>), verified; None without it.

    engine is the EnginePin whose root is <data>/engines/kaiju/<build id>. A package that is there but is not the
    pinned build (another manifest, or a file changed) stops the build: it is never used, nor skipped silently."""
    from metapool.results.kaiju_outputs import PinnedPackage
    root = Path(engine.root).parents[2] / "tools" / "metapool" / BUILD_ID
    if not (root / "tools.json").is_file():
        return None
    package = PinnedPackage(root, "tools.json", MANIFEST_SHA256, KIND)
    package.verify()
    return root / "bin" / "mppack"


def _run(argv: list, check: Callable[[], None] | None) -> str:
    """Run mppack; Stop (check() raising) ends it. Its refusals become Refusal, anything else OSError."""
    # A session of its own, as every engine of a job has: killed outright, this Python leaves mppack writing
    # into the pack, and only a process that leads its own session is found by stop_left_behind.
    process = subprocess.Popen([str(argument) for argument in argv], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               stdin=subprocess.DEVNULL, text=True, errors="replace",
                               **({"start_new_session": True} if sys.platform == "linux" else {}))
    try:
        while True:
            try:
                out, err = process.communicate(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                if check is not None:
                    check()
    except BaseException:
        process.kill()
        process.communicate()
        raise
    if process.returncode:
        kind, _, message = err.strip().partition(": ")
        if kind in ("PreparedFormatError", "ValueError"):
            raise Refusal(kind, message)
        raise OSError(f"mppack {argv[1]} failed (exit {process.returncode}): {err.strip()[:500]}")
    return out


def split(tool: Path, fasta: Path, known: Iterable[int], ids: list[str], pack: Path,
          check: Callable[[], None] | None = None) -> tuple[dict, list[tuple[int, int, str]]]:
    """`mppack split` into the pack folder: (facts, [(taxid, first record, its name)] sorted by taxid).

    known: the taxids of the taxonomy as the Python read nodes.dmp (Taxonomy.parents), so a record's taxon is
    known to mppack exactly when it is known to the Python split (v2; v1 read nodes.dmp itself, more narrowly)."""
    stamp = secrets.token_hex(6)
    facts_path, taxa_path = pack.parent / f".mppack-{stamp}.json", pack.parent / f".mppack-{stamp}.taxa.tsv"
    known_path = pack.parent / f".mppack-{stamp}.known"
    try:
        known_path.write_text("".join(f"{taxid}\n" for taxid in sorted(known)), encoding="ascii")
        _run([tool, "split", "--fasta", fasta, "--known", known_path, "--pack", pack, "--ids", ",".join(ids),
              "--facts", facts_path, "--taxa", taxa_path], check)
        facts = json.loads(facts_path.read_text(encoding="utf-8"))
        taxa = []
        with taxa_path.open(encoding="ascii") as stream:
            for line in stream:
                taxid, record, name = line.rstrip("\n").split("\t")
                taxa.append((int(taxid), int(record), name))
    finally:
        for path in (facts_path, taxa_path, known_path):
            path.unlink(missing_ok=True)
    if [part["id"] for part in facts["parts"]] != list(ids) or facts.get("schema_version") != 1:
        raise OSError("mppack split answered for other parts")
    return facts, taxa


def part_fasta(tool: Path, folder: Path, part: str, target: Path, check: Callable[[], None] | None = None) -> dict:
    """`mppack fasta`: one part's FASTA from the pack; {"sha256", "records", "bytes"} as write_part_fasta."""
    return json.loads(_run([tool, "fasta", "--pack", folder, "--part", part, "--out", target], check))


def restore(tool: Path, folder: Path, ids: list[str], target: Path, check: Callable[[], None] | None = None) -> dict:
    """`mppack restore`: the whole prepared FASTA; {"sha256", "records", "bytes"} as restore_prepared_fasta."""
    return json.loads(_run([tool, "restore", "--pack", folder, "--ids", ",".join(ids), "--out", target], check))
