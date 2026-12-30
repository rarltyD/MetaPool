"""Build the Kaiju "viruses" database (NCBI RefSeq viral genomes) as a MetaPool database.

Runs inside the MetaPool WSL system (or Ubuntu) with the runtime's Python:

  R=$(ls -d ~/metapool-wsl-runtime-v* | sort -V | tail -1)
  $R/runtime/python/launch-python -B scripts/build_viruses.py

Same proteins as `kaiju-makedb -s viruses` of Kaiju 1.10.3: every /translation
of refseq/release/viral/viral.N.genomic.gbff.gz, named protein_id_taxid, with
B/Z replaced by D/E and only the 20 amino acids kept (kaiju-gbk2faa.pl), and
taxon IDs renamed by merged.dmp. Differences that do not change any search:
one line per protein, and proteins left without letters are not written
(Kaiju's database length does not count them). The reader
(database/genbank_proteins.py) follows kaiju-gbk2faa.pl line by line;
tests/runtime/check_viruses.py compares it with the unchanged Perl script on
the whole release.

Steps (each restartable with the same command; one builder per --work):
  1. The RefSeq release number and the MD5 of its viral files
     (release-catalog/release<N>.files.installed) are read first and kept: files
     of another release are refused. Downloads continue after any break.
  2. Proteins -> <work>/kaiju_db_viruses.faa.
  3. Parts by memory (database/sizing.py; a laptop needs one), the disk-saving
     build (database/lean_build.py), the Kaiju last-letter probe of every part,
     publication in the runtime's databases (the window's list), pins.

The database is small (release 237: ~0.3 GB of index): any PC with 8 GB works.
"""
from __future__ import annotations

import argparse
import fcntl
import gzip
import json
import os
from pathlib import Path
import re
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
import build_nr_euk as base  # noqa: E402  (downloads, durable files, disk checks)
from metapool import kaiju_pins  # noqa: E402
from metapool.database.catalog import DatabaseCatalog  # noqa: E402
from metapool.database.genbank_proteins import gbk_proteins, merged_taxa  # noqa: E402
from metapool.database.lean_build import build_database_lean, disk_need_bytes  # noqa: E402
from metapool.database.manager import database_id  # noqa: E402
from metapool.database.sizing import BUILD_FACTOR, GIB, INDEX_PER_LETTER  # noqa: E402
from metapool.engines.kaiju.registry import (EngineError, EngineRegistry, default_hash_store,  # noqa: E402
                                             sha256_file, use_hash_store)
from metapool.results.packed_reference import database_packed_reference  # noqa: E402
from metapool.platform.disk import in_wsl, linux_disk_file  # noqa: E402
from metapool.platform.process import stoppable  # noqa: E402
from metapool.runtime.selection import complete_runtimes  # noqa: E402
from nr_euk_from_fmi import PackageRefused, part_sequences, probe  # noqa: E402

RELEASE = "refseq/release/RELEASE_NUMBER"
VIRAL = "refseq/release/viral"
GENOMES = re.compile(r"viral\.[1-9][0-9]?\.genomic\.gbff\.gz")  # what kaiju-makedb downloads
UPSTREAM = base.UPSTREAM
log = base.log


def write_proteins(sources: list[Path], merged: dict, target: Path) -> dict:
    """kaiju_db_viruses.faa: '>protein_id_taxid' and the letters on one line."""
    counts = {"records": 0, "residues": 0, "empty_skipped": 0, "taxa_renamed": 0}
    temporary = target.with_name(target.name + ".writing")
    with temporary.open("wb") as out:
        for source in sources:
            with gzip.open(source, "rb") as stream:
                for protein, taxid, letters in gbk_proteins(stream):
                    if taxid is None:
                        raise RuntimeError(f"{source.name}: a translation before any taxon")
                    if not protein:
                        raise RuntimeError(f"{source.name}: a translation without a protein_id (taxon {taxid.decode()})")
                    if not letters:
                        counts["empty_skipped"] += 1
                        continue
                    if taxid in merged:
                        taxid = merged[taxid]
                        counts["taxa_renamed"] += 1
                    out.write(b">" + protein + b"_" + taxid + b"\n" + letters + b"\n")
                    counts["records"] += 1
                    counts["residues"] += len(letters)
        out.flush()
        os.fsync(out.fileno())
    counts["bytes"] = temporary.stat().st_size
    temporary.replace(target)
    base.durable_dir(target.parent)
    return counts


def remote_text(relative, local_dir) -> str:
    def read():
        with base.open_source(relative, local_dir) as stream:
            return stream.read().decode()
    return base.with_retries(relative, read)


def main():
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--work", type=Path, default=Path.home() / "viruses_build", help="temporary files (default ~/viruses_build)")
    cli.add_argument("--db-id", type=database_id, help="database ID (default viruses_refseq_<release>; kept for later runs)")
    cli.add_argument("--runtime", type=Path, help="MetaPool WSL runtime (default: the newest ~/metapool-wsl-runtime-v*)")
    cli.add_argument("--databases", type=Path, help="where the database is published (default <runtime>/databases)")
    cli.add_argument("--threads", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    cli.add_argument("--target-ram-gb", type=float, help="memory (GiB) of the PC that will run the analyses (default: this PC)")
    cli.add_argument("--parts", type=int, help="number of parts instead of the memory plan (kept for later runs)")
    cli.add_argument("--local-downloads", help="folder with already downloaded files, used if present")
    cli.add_argument("--skip-disk-check", action="store_true")
    args = cli.parse_args()
    if args.parts is not None and not 1 <= args.parts <= 256:
        sys.exit("--parts must be from 1 to 256")
    use_hash_store(default_hash_store())
    runtime = args.runtime or next(reversed(complete_runtimes(Path.home())), None)
    if runtime is None:
        sys.exit("No MetaPool runtime in the home folder: install MetaPool first, or give --runtime")
    worker = json.loads((runtime / "worker-manifest.json").read_text(encoding="utf-8"))
    engine = EngineRegistry(Path(worker["engines_root"])).pin(UPSTREAM)
    work = args.work.absolute()
    downloads, taxonomy = work / "downloads", work / "taxonomy"
    downloads.mkdir(parents=True, exist_ok=True)
    lock = open(work / "build.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit(f"Another builder is already running on {work}. Nothing was started.")

    state_path = work / "state.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {"schema_version": 1}

    def save():
        base.mark(state_path, json.dumps(state, indent=2))

    # 1. One RefSeq release: its number and the MD5 of its files, before any file.
    if "release" not in state:
        release = remote_text(RELEASE, args.local_downloads).strip()
        if not release.isdigit():
            sys.exit(f"Unexpected RefSeq release number {release!r}")
        installed = remote_text(f"refseq/release/release-catalog/release{release}.files.installed", args.local_downloads)
        files = {}
        for line in installed.splitlines():
            fields = line.split()
            if len(fields) == 2 and GENOMES.fullmatch(fields[1]):
                files[fields[1]] = fields[0]
        if not files or remote_text(RELEASE, args.local_downloads).strip() != release:
            sys.exit("NCBI is publishing a new RefSeq release right now (or lists no viral genomes): start again later")
        state.update(release=release, files=dict(sorted(files.items(), key=lambda item: int(item[0].split(".")[1]))),
                     db_id=args.db_id or f"viruses_refseq_{release}",
                     databases=str((args.databases or runtime / "databases").absolute()))
        save()
    release, db_id, databases = state["release"], state["db_id"], Path(state["databases"])
    for key, given in (("db_id", args.db_id), ("databases", args.databases and str(args.databases.absolute()))):
        if given is not None and given != state[key]:
            sys.exit(f"{work} holds a build with {key} = {state[key]!r}, not {given!r}: continue it without this "
                     "option, or give another --work folder")
    if args.parts and state.get("parts") != args.parts and "parts" in state:
        sys.exit(f"{work} holds a build with {state['parts']} parts: continue it without --parts, or give another --work")
    databases.mkdir(exist_ok=True)
    destination = databases / db_id
    held = base.hold_destination(destination)  # noqa: F841  (the name keeps the lock until the process ends)
    if destination.exists():
        sys.exit(f"{destination} already exists: the database is built (or choose another --db-id)")
    log(f"RefSeq release {release}: {len(state['files'])} viral genome file(s) -> {db_id}")

    def replaced():
        if remote_text(RELEASE, args.local_downloads).strip() != release:
            base.abort(f"NCBI published RefSeq release after {release} while this one was read: remove {work} and "
                       "start again.", 3)
    try:
        for name, md5 in state["files"].items():
            base.download(f"{VIRAL}/{name}", downloads / name, args.local_downloads, md5, on_mismatch=replaced)
        base.fetch("pub/taxonomy/taxdump.tar.gz", downloads / "taxdump.tar.gz", args.local_downloads)
    except RuntimeError as error:
        replaced()
        sys.exit(f"Stopped: {error}. Run the same command to continue.")
    if not taxonomy.is_dir():
        base.extract_taxonomy(downloads / "taxdump.tar.gz", taxonomy)
    if "taxdump_md5" not in state:
        state["taxdump_md5"] = base.md5_file(downloads / "taxdump.tar.gz")
        save()

    # 2. Proteins
    fasta = work / "kaiju_db_viruses.faa"
    if "proteins" not in state or not fasta.exists() or fasta.stat().st_size != state["proteins"]["bytes"]:
        log("2/4 Reading the proteins of the genomes")
        state["proteins"] = write_proteins([downloads / name for name in state["files"]],
                                           merged_taxa(taxonomy / "merged.dmp"), fasta)
        save()
    proteins = state["proteins"]
    log(f"    {proteins['records']:,} proteins, {proteins['residues']:,} letters "
        f"({proteins['empty_skipped']} without letters left out, {proteins['taxa_renamed']} taxon IDs renamed by merged.dmp)")

    # 3. Parts, build, probe, publication
    if "parts" not in state:
        index = proteins["residues"] * INDEX_PER_LETTER
        target = (args.target_ram_gb or base.mem_total_bytes() / GIB) * GIB
        if args.parts:
            state["parts"] = args.parts
        elif BUILD_FACTOR * index < 0.5 * min(target, base.mem_total_bytes()):
            state["parts"] = 1  # small beside the memory: the 8 GiB reserve of the plan is for large databases
        else:
            state["parts"] = base.planned(index, target)["parts"]
        save()
    parts = state["parts"]
    need = disk_need_bytes(proteins["residues"], proteins["records"], parts)
    if not args.skip_disk_check:
        vhdx = linux_disk_file() if in_wsl() else None
        if base.free_bytes(databases) < need["peak"] or base.windows_missing(vhdx, databases, need["peak"]) > 0:
            sys.exit(f"Not enough disk: the build needs ~{base.gb(need['peak'])} on {databases} "
                     "(and on the Windows drive of the Linux disk)")
    report = {"schema_version": 1, "db_id": db_id, "refseq_release": release, "proteins": proteins, "parts": parts}

    def check_package(root: Path, database: dict) -> None:
        log("    Checking every part for the Kaiju last-letter bug")
        report["probe"] = {}
        for part in database["parts"]:
            result = probe(engine, root / "nodes.dmp", part_sequences(root, database, part), root / part["index"], work)
            report["probe"][part["id"]] = result
            if not result["all_full_length"]:
                raise PackageRefused(f"Part {part['id']} fails the last-letter probe {result['lengths']}: build in "
                                     "another --work folder with another --parts (docs/kaiju_last_letter_bug.md)")

    receipts = {"kind": "ncbi-refseq-viral-genomes", "refseq_release": release, "files": state["files"],
                "taxdump_md5": state["taxdump_md5"], "empty_proteins_left_out": proteins["empty_skipped"],
                "filter": (f"every /translation, kaiju-gbk2faa.pl rules (Kaiju {kaiju_pins.VERSION}), "
                           "taxon IDs renamed by merged.dmp"),
                "tools": {"build_viruses.py": sha256_file(Path(__file__).resolve())}}
    log(f"3/4 Building {db_id}: {parts} part(s), {args.threads} threads")
    started = time.monotonic()
    try:
        build_database_lean(engine, fasta, taxonomy / "nodes.dmp", destination, db_id, parts, threads=args.threads,
                            names=taxonomy / "names.dmp", source_provenance=receipts,
                            expected_counts=(proteins["records"], proteins["residues"]),
                            on_progress=lambda message: log("    " + message), before_publication=check_package)
    except EngineError as error:
        if isinstance(error.__cause__, PackageRefused):
            sys.exit(f"{error.__cause__}. Nothing was published.")
        raise
    log("4/4 Pinning every file as a job does")
    pin = DatabaseCatalog.pin(destination, engine)
    database_packed_reference(pin.protein_pack, pin.replay_sources[0][1], tuple(part.part_id for part in pin.parts))
    report.update(seconds=round(time.monotonic() - started), path=str(destination),
                  bytes=sum(path.stat().st_size for path in destination.rglob("*") if path.is_file()),
                  database_json_sha256=sha256_file(destination / "database.json"))
    base.mark(work / f"build_viruses.{db_id}.json", json.dumps(report, indent=2) + "\n")
    log(f"    Done: {destination} ({parts} part(s), {report['bytes'] / 1e9:.2f} GB). {work} can be removed.")


if __name__ == "__main__":
    sys.exit(stoppable(main, "Stopped. Run the same command to continue."))
