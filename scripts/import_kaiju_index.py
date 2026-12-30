"""Use a downloaded Kaiju index as it is: a MetaPool database of ONE part.

On a PC whose memory holds the whole index (e.g. nr_euk 2023, 187 GB, on 256 GB)
this is the fastest MetaPool database: every analysis is ordinary monolithic Kaiju
(one search per read instead of one per part), and no rebuild is needed.

Runs inside the MetaPool WSL system with the runtime's Python:

  ~/metapool-wsl-runtime-v*/runtime/python/launch-python -B scripts/import_kaiju_index.py \\
      --fmi /mnt/d/db/kaiju_db_nr_euk.fmi --nodes /mnt/d/db/nodes.dmp --names /mnt/d/db/names.dmp \\
      --db-id nr_euk_2023_whole [--proteins-from ~/metapool-wsl-runtime-vN/databases/nr_euk_2023]

Steps:
  1. The index itself: a Kaiju index with the letters of kaiju-makedb (every index
     Kaiju publishes) or of MetaPool's builder, not of a length where Kaiju 1.10.3
     counts wrongly. Room for the copy: in the runtime and on the Windows drive that
     holds the Linux disk. Memory (MemAvailable) for one Kaiju process holding the
     index (refused below; --skip-memory-check).
  2. Copy the index, nodes.dmp and names.dmp into a private staging folder of the
     runtime's databases, hashing while copying; the copy is then read once more
     and must give the same SHA-256 (it also enters the worker's hash store, so the
     first job does not read the index again).
  3. Kaiju last-letter probe (docs/kaiju_last_letter_bug.md): 20 pieces of the
     index's own proteins ending in Y (all there are, in a small one; the log and
     the receipt say how many) must be found at full length. Proteins come
     from --proteins-from (a MetaPool database of the same proteins, e.g. the
     nr_euk built from this index) or from the index itself (mpfmi extract).
  4. Only then the package is published (<runtime>/databases/<db-id>); a failed
     probe publishes nothing.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
from metapool.database.catalog import DatabaseCatalog  # noqa: E402
from metapool.database.format import bwt_length, end_of_bwt_refusal, fmi_header, kaiju_end_of_bwt_error  # noqa: E402
from metapool.database.manager import _identifier  # noqa: E402
from metapool.kaiju_pins import INDEX_FORMAT, UPSTREAM_BUILD  # noqa: E402
from metapool.engines.kaiju.registry import (EngineError, EngineRegistry, default_hash_store,  # noqa: E402
                                             sha256_file, use_hash_store)
from metapool.platform.disk import planning_room  # noqa: E402
from metapool.platform.process import stoppable  # noqa: E402
from metapool.platform.unfinished import claimed, claims_of, sweep  # noqa: E402
from metapool.runtime.selection import complete_runtimes  # noqa: E402
from nr_euk_from_fmi import log, mem_available_gb, packaged_mpfmi, part_sequences, probe  # noqa: E402

UPSTREAM = UPSTREAM_BUILD
MPFMI = packaged_mpfmi(Path.home() / ".local/share/metapool")


def copy_hashed(source: Path, target: Path) -> str:
    digest = hashlib.sha256()
    with source.open("rb") as reader, target.open("xb") as writer:
        while block := reader.read(64 * 1024 * 1024):
            digest.update(block)
            writer.write(block)
        writer.flush()
        os.fsync(writer.fileno())
    return digest.hexdigest()


def newest_runtime() -> Path:
    runtimes = complete_runtimes(Path.home())
    if not runtimes:
        raise SystemExit("No MetaPool runtime in the home folder")
    return runtimes[-1]


def check_index(fmi: Path, index_format: str) -> dict:
    """What the database list asks of an index, asked before ~200 GB are copied, and whether it is whole: a
    download or a copy cut short would be found only after the copy, by the probe. mpfmi adds up the sections, for
    which it reads the names and the lengths of the proteins (about 9 of nr_euk's 187 GB)."""
    try:
        header = fmi_header(fmi, index_format)
    except (EngineError, OSError) as error:
        raise SystemExit(f"{fmi} cannot be used as a Kaiju index: {error}") from error
    length = bwt_length(**header)
    if kaiju_end_of_bwt_error(length):
        raise SystemExit(end_of_bwt_refusal("the whole index", length)
                         + ". Build the database in parts from it instead (scripts/nr_euk_from_fmi.py)")
    if MPFMI.is_file():
        told = subprocess.run([str(MPFMI), "info", "--fmi", str(fmi)], capture_output=True, text=True)
        if told.returncode:
            said = told.stderr.strip().splitlines()
            raise SystemExit(f"{fmi} is not a whole Kaiju index: {said[-1] if said else 'mpfmi could not read it'}")
    return header


def index_proteins(fmi: Path, scratch: Path, count: int = 4000):
    """A few thousand of the index's own proteins, all of them when it holds fewer (mpfmi extract, on demand)."""
    out, count = scratch / "probe-proteins.faa", min(count, fmi_header(fmi, INDEX_FORMAT)["record_count"])
    subprocess.run([str(MPFMI), "extract", "--fmi", str(fmi), "--out", str(out), "--first", "0",
                    "--count", str(count), "--skip-empty", "--mmap"], check=True)
    with out.open() as source:
        for line in source:
            if not line.startswith(">"):
                yield line.strip()


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--fmi", type=Path, required=True)
    cli.add_argument("--nodes", type=Path, required=True)
    cli.add_argument("--names", type=Path, required=True)
    cli.add_argument("--db-id", required=True)
    cli.add_argument("--runtime", type=Path)
    cli.add_argument("--proteins-from", type=Path, help="A MetaPool database of the same proteins (for the probe)")
    cli.add_argument("--skip-memory-check", action="store_true")
    args = cli.parse_args()
    try:
        _identifier(args.db_id)
    except (EngineError, ValueError) as error:
        raise SystemExit(f"--db-id {args.db_id!r}: {error}") from error
    engine = EngineRegistry(Path.home() / ".local/share/metapool/engines/kaiju").pin(UPSTREAM)
    header = check_index(args.fmi, engine.index_format)
    runtime = (args.runtime or newest_runtime()).resolve()
    databases = runtime / "databases"
    destination = databases / args.db_id
    if destination.exists():
        raise SystemExit(f"A database {args.db_id} already exists: {destination}")
    sweep(claims_of(runtime))       # the copy of an import that was killed
    sizes = {name: path.stat().st_size for name, path in (("fmi", args.fmi), ("nodes", args.nodes), ("names", args.names))}
    need = sum(sizes.values())
    room = planning_room(databases)
    log(f"1/4 Index {sizes['fmi'] / 1e9:.1f} GB, {header['record_count']:,} proteins; free for the runtime "
        f"{room.free / 1e9:.1f} GB{room.where()}")
    if room.free < need * 1.02:
        raise SystemExit(f"Not enough disk for the copy: {need / 1e9:.1f} GB needed{room.where()}")
    available = mem_available_gb()
    if available < sizes["fmi"] / 1e9 * 1.05 and not args.skip_memory_check:
        raise SystemExit(f"Kaiju holds the whole index in memory (~{sizes['fmi'] / 1e9:.0f} GB); this Linux has "
                         f"{available:.0f} GB available. Give WSL more memory (.wslconfig) or build parts instead.")
    with claimed(claims_of(runtime), databases / f".{args.db_id}.importing-{uuid.uuid4().hex[:12]}") as staging:
        take(args, engine, staging, destination)


def take(args, engine, staging: Path, destination: Path) -> None:
    """The index and its taxonomy copied into `staging`, probed, and given their name."""
    (staging / "index").mkdir(parents=True)
    try:
        log("2/4 Copying the index (hashing while copying)")
        digests = {"fmi": copy_hashed(args.fmi, staging / "index" / "part0001.fmi"),
                   "nodes": copy_hashed(args.nodes, staging / "nodes.dmp"),
                   "names": copy_hashed(args.names, staging / "names.dmp")}
        use_hash_store(default_hash_store())
        for name, path in (("fmi", staging / "index/part0001.fmi"), ("nodes", staging / "nodes.dmp"),
                           ("names", staging / "names.dmp")):
            if sha256_file(path) != digests[name]:
                raise SystemExit(f"The copy of {name} differs from what was read: nothing published")
        log("3/4 Kaiju last-letter probe on the whole index")
        if args.proteins_from:
            source = json.loads((args.proteins_from / "database.json").read_text(encoding="utf-8"))
            sequences = part_sequences(args.proteins_from, source, source["parts"][0])
        else:
            sequences = index_proteins(staging / "index/part0001.fmi", staging)
        checked = probe(engine, staging / "nodes.dmp", sequences, staging / "index/part0001.fmi", staging)
        (staging / "probe-proteins.faa").unlink(missing_ok=True)
        if not checked["all_full_length"]:
            raise SystemExit(f"The index fails the last-letter probe {checked['lengths']}: Kaiju would shorten "
                             "matches ending in Y; build the database in parts instead (nr_euk_from_fmi.py)")
        log(f"    pieces of its proteins found at full length: {checked['queries']}")
        manifest = {"schema_version": 1, "db_id": args.db_id, "ready": True,
                    "created_at_utc": datetime.now(timezone.utc).isoformat(),
                    "index_format": engine.index_format, "required_patchset": None,
                    "taxonomy": {"path": "nodes.dmp", "sha256": digests["nodes"]},
                    "names": {"path": "names.dmp", "sha256": digests["names"]},
                    "parts": [{"id": "part0001", "index": "index/part0001.fmi", "sha256": digests["fmi"]}],
                    "provenance": {"kind": "imported-kaiju-index", "source_fmi": str(args.fmi),
                                   "source_sha256": digests["fmi"], "probe": checked},
                    "builder": {"build_id": engine.build_id, "upstream_commit": engine.upstream_commit,
                                "manifest_sha256": engine.manifest_hash}}
        (staging / "database.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        DatabaseCatalog.pin(staging, engine, contents=False)
        staging.rename(destination)
        log(f"4/4 Published {destination} (one part: analyses run as monolithic Kaiju)")
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


if __name__ == "__main__":
    sys.exit(stoppable(main, "Stopped; nothing was published."))
