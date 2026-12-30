"""A database of an earlier version -> the 13-bit protein format.

usage (runtime Python inside the MetaPool Linux system):
  launch-python -B scripts/convert_database.py --database <runtime>/databases/OLD_ID --db-id NEW_ID

Every new database keeps its proteins three letters per 13 bits
(<part>.r13, packed proteins v2). A database built earlier (one byte per letter,
<part>.seq) still works; this makes a converted copy NEXT to it, under a new ID:

  - indexes, nodes.dmp and names.dmp are hard links (no copy, no new index:
    the Kaiju indexes do not depend on the protein format); a plain copy if the
    file system has no hard links;
  - proteins/ is written again in the 13-bit format from the old files (same
    records, order, names, taxa), with its own taxonomy.sqlite and manifest;
  - database.json is the old one with the new ID, the new pack pin and
    provenance.converted_from (old ID, old database.json and pack SHA-256).

Checked before the new database appears (it is written in a hidden folder and
renamed): every part's letters decoded from .r13 equal the old .seq byte for byte,
every other pack array is byte-identical, and the new package passes the same pin
check a job does. The old database is not changed; remove it yourself when the
new one works (`ls ~/metapool-wsl-runtime-vN/databases`). Exit 0 = converted.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from metapool.database.catalog import DatabaseCatalog  # noqa: E402
from metapool.database.manager import _identifier  # noqa: E402
from metapool.engines.kaiju.registry import EngineError, EngineRegistry, sha256_file  # noqa: E402
from metapool.platform.process import stoppable  # noqa: E402
from metapool.results import residue_codec as codec  # noqa: E402
from metapool.results.mem_replay import MemReplayError  # noqa: E402
from metapool.results.packed_reference import (PACKED, PLAIN, PackWriter, _Part,  # noqa: E402
                                               database_packed_reference, pack_encoding)

CHUNK_RECORDS = 1 << 20  # records per write (bounded memory on any part size)
SLICE = 1 << 24          # letters compared per step


def link_or_copy(source: Path, target: Path) -> str:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, target)
        return "link"
    except OSError:
        shutil.copy2(source, target)
        return "copy"


def convert_pack(old: Path, new: Path, parts: list[str], nodes: Path, old_manifest: dict) -> dict:
    writer = PackWriter(new, parts, encoding=PACKED)
    taxa = set()
    try:
        for part in parts:
            view = _Part(old, part)
            if view.encoding != PLAIN:
                raise SystemExit(f"{part}: already 13-bit")
            for first in range(0, view.records, CHUNK_RECORDS):
                last = min(view.records, first + CHUNK_RECORDS)
                tax = bytes(view.maps["tax"][8 * first:8 * last])
                taxa.update(memoryview(tax).cast("Q"))
                writer.extend(part, last - first, view.off[last] - view.off[first],
                              view.noff[last] - view.noff[first],
                              seq=bytes(view.seq[view.off[first]:view.off[last]]),
                              names=bytes(view.names[view.noff[first]:view.noff[last]]),
                              off=bytes(view.maps["off"][8 * (first + 1):8 * (last + 1)]),
                              noff=bytes(view.maps["noff"][8 * (first + 1):8 * (last + 1)]),
                              ord=bytes(view.maps["ord"][8 * first:8 * last]), tax=tax)
        writer.taxa = taxa
        writer.max_residues = old_manifest["max_protein_residues"]
        writer.max_record_bytes = old_manifest["max_record_bytes"]
        manifest = writer.finish(nodes)
    finally:
        if writer.supported:
            writer._close()
    if manifest is None:
        raise SystemExit("the taxonomy cannot be read for the packed proteins")
    return manifest


def compare(old: Path, new: Path, parts: list[str]) -> dict:
    """Letters decoded from .r13 = old .seq; every other array byte-identical."""
    facts = {}
    for part in parts:
        before, after = _Part(old, part), _Part(new, part)
        letters = before.off[before.records]
        if after.encoding != PACKED or after.records != before.records or after.off[after.records] != letters:
            raise SystemExit(f"{part}: the converted part has other counts")
        for start in range(0, letters, SLICE):
            stop = min(letters, start + SLICE)
            if bytes(after.seq[start:stop]) != bytes(before.seq[start:stop]):
                raise SystemExit(f"{part}: letters {start}..{stop} differ after conversion")
        for suffix in ("off", "noff", "ord", "tax", "names"):
            if hashlib.sha256(before.maps[suffix]).digest() != hashlib.sha256(after.maps[suffix]).digest():
                raise SystemExit(f"{part}: {suffix} differs after conversion")
        facts[part] = {"records": before.records, "letters": letters,
                       "seq_bytes": (old / f"{part}.seq").stat().st_size,
                       "r13_bytes": (new / f"{part}.r13").stat().st_size}
    return facts


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--database", type=Path, required=True)
    cli.add_argument("--db-id", required=True, help="ID of the converted database (a new folder next to the old)")
    cli.add_argument("--engines", type=Path, default=Path.home() / ".local/share/metapool/engines/kaiju")
    args = cli.parse_args()
    source = args.database.absolute()
    new_id = _identifier(args.db_id)
    target = source.parent / new_id
    if target.exists():
        raise SystemExit(f"{target} already exists; choose another --db-id")
    data = json.loads((source / "database.json").read_text(encoding="utf-8"))
    engine = EngineRegistry(args.engines).pin(data["builder"]["build_id"])
    pack = data.get("protein_pack")
    if not pack:
        raise SystemExit("This database has no packed proteins (built by an early version of MetaPool): build it again")
    old_proteins = source / Path(pack["path"]).parent
    if pack_encoding(old_proteins / "manifest.json") != PLAIN:
        raise SystemExit("This database already keeps its proteins in the 13-bit format")
    old_manifest = json.loads((old_proteins / "manifest.json").read_text(encoding="utf-8"))
    parts = [part["id"] for part in data["parts"]]
    # The old database is whole before anything is read, its letters too: the catalogue leaves the files of a pack
    # to its own reader, and a letter changed in a `.seq` would be read, encoded, compared with itself and pinned
    # anew as whole.
    try:
        DatabaseCatalog.pin(source, engine).verify(engine)
        database_packed_reference(old_proteins / "manifest.json", pack["sha256"], tuple(parts))
    except (EngineError, MemReplayError) as error:
        raise SystemExit(f"{source} is damaged and was not converted: {error}") from error
    staging = source.parent / f".{new_id}.converting"
    # one conversion per ID at a time. Without it a second run removed the staging
    # folder of a running one (and its failure handler removed it again). The lock is released
    # when the process ends, however it ends; the small hidden file stays.
    import fcntl
    lock = os.open(source.parent / f".{new_id}.converting.lock", os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit(f"Another conversion to {new_id} is running; wait for it to finish") from None
    if staging.exists():
        shutil.rmtree(staging)  # an interrupted conversion of this ID: begin again
    staging.mkdir()
    try:
        how = {}
        for name in [part["index"] for part in data["parts"]] + [data["taxonomy"]["path"]] + \
                ([data["names"]["path"]] if data.get("names") else []):
            how[name] = link_or_copy(source / name, staging / name)
        for name in ("commands.jsonl",):
            if (source / name).is_file():
                shutil.copy2(source / name, staging / name)
        print(f"converting the proteins of {len(parts)} part(s)...", flush=True)
        manifest = convert_pack(old_proteins, staging / "proteins", parts, staging / data["taxonomy"]["path"], old_manifest)
        facts = compare(old_proteins, staging / "proteins", parts)
        converted = dict(data, db_id=new_id, created_at_utc=datetime.now(timezone.utc).isoformat(),
                         protein_pack={"path": "proteins/manifest.json",
                                       "sha256": sha256_file(staging / "proteins" / "manifest.json")})
        converted["provenance"] = dict(data["provenance"], residue_encoding=PACKED, converted_from={
            "db_id": data["db_id"], "database_json_sha256": sha256_file(source / "database.json"),
            "protein_pack_sha256": pack["sha256"], "tool": "scripts/convert_database.py"})
        (staging / "database.json").write_text(json.dumps(converted, indent=2) + "\n", encoding="utf-8")
        pin = DatabaseCatalog.pin(staging, engine)
        pin.verify(engine, contents=any(kind == "copy" for kind in how.values()))  # links: hashed above
        database_packed_reference(pin.protein_pack, converted["protein_pack"]["sha256"], tuple(parts))
        from metapool.database.methods import write as write_methods
        write_methods(staging)  # which methods the new database is for
        staging.rename(target)
    except BaseException:
        # a failed or stopped conversion leaves no hidden copy (new proteins of the
        # whole database); links to the old files go, the old database is untouched
        shutil.rmtree(staging, ignore_errors=True)
        raise
    seq = sum(fact["seq_bytes"] for fact in facts.values())
    r13 = sum(fact["r13_bytes"] for fact in facts.values())
    print(json.dumps({"converted": str(target), "from": str(source), "parts": facts, "files": how,
                      "residue_bytes": {"seq": seq, "r13": r13}, "records": manifest["records"]}, indent=1))
    print(f"Done: {new_id} ({r13 / 1e9:.2f} GB of residues instead of {seq / 1e9:.2f} GB). The old database "
          f"{data['db_id']} is unchanged.")
    return 0


if __name__ == "__main__":
    sys.exit(stoppable(main, "Stopped; nothing was published and the old database is unchanged."))
