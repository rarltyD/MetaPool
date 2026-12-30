"""Turn a downloaded Kaiju index (kaiju_db_nr_euk.fmi + nodes.dmp + names.dmp)
into an ordinary MetaPool database of several parts.

Runs inside the MetaPool WSL system (or Ubuntu) with the runtime's Python:

  ~/metapool-wsl-runtime-v*/runtime/python/launch-python -B scripts/nr_euk_from_fmi.py \\
      --fmi /mnt/e/nr_euk_2023/kaiju_db_nr_euk.fmi --nodes /mnt/e/nr_euk_2023/nodes.dmp \\
      --names /mnt/e/nr_euk_2023/names.dmp --work /mnt/e/work --db-id nr_euk_2023 --threads 16

Steps (each can be restarted; finished steps are kept):
  1. mpfmi info: counts and the memory the restore needs (~1.2 bytes per letter);
     stops if MemAvailable is lower.
  2. mpfmi extract: the proteins in their original file order
     (<work>/kaiju_db_nr_euk.faa), Kaiju's own retrieve_seq for every protein.
     Verified on MetaPool test indexes: the FASTA equals the source byte for byte
     and kaiju-mkbwt on it rebuilds the same .fmi (docs/nr_euk_from_fmi.md).
  3. build_database (the MetaPool builder): whole proteins distributed over
     ceil(letters / --part-letters) parts, one index per part, the packed
     proteins MEM and Greedy read (proteins/), pins.
  4. Before publication, every part index of the staged package passes the
     Kaiju last-letter probe (docs/kaiju_last_letter_bug.md). Only then the
     package appears in the window's database list (<runtime>/databases/<id>);
     a failing part publishes nothing, its big files are removed, logs kept.
  5. Every file pinned as a job pins it, its digest kept in the worker's hash
     store: the first job does not read the database again. A report:
     <work>/nr_euk_from_fmi.<db-id>.json.
"""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from metapool.database.catalog import DatabaseCatalog  # noqa: E402
from metapool.database.format import fmi_header  # noqa: E402
from metapool.database.manager import build_database, database_id  # noqa: E402
from metapool.kaiju_pins import UPSTREAM_BUILD  # noqa: E402
from metapool.engines.kaiju.registry import (EngineError, EngineRegistry, contained_path,  # noqa: E402
                                             default_hash_store, sha256_file, use_hash_store)
from metapool.platform.process import stoppable  # noqa: E402
from metapool.results.mem_replay import ReplayLimits  # noqa: E402
from metapool.results.packed_reference import PackedReference, database_packed_reference  # noqa: E402
from metapool.runtime.selection import complete_runtimes  # noqa: E402

UPSTREAM = UPSTREAM_BUILD
PART_LETTERS = 2_800_000_000  # ~4 GB index per part; building one needs ~9 GB RAM


class PackageRefused(Exception):
    """The staged database is not published; the message says what to do."""


def log(message: str) -> None:
    print(time.strftime("%H:%M:%S"), message, flush=True)


def mem_available_gb() -> float:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) / 1e6
    return 0.0


def packaged_mpfmi(store: Path) -> Path:
    """The newest installed mpfmi; the place of the one this release brings when there is none."""
    places = [store / f"tools/metapool/mpfmi-{name}/bin/mpfmi"
              for name in ("v2-linux-ubuntu24-v2", "v2-linux-ubuntu24-v1", "v1-linux-ubuntu24-v1")]
    return next((path for path in places if path.exists()), places[0])


def said_by(argv: list) -> str:
    """What mpfmi prints; its refusal (a cut or damaged index, a full disk) is this script's own."""
    done = subprocess.run([str(item) for item in argv], capture_output=True, text=True)
    if done.returncode:
        said = done.stderr.strip().splitlines()
        sys.exit(said[-1] if said else f"{argv[0]} ended with code {done.returncode}")
    return done.stdout


def info(mpfmi: Path, fmi: Path) -> dict:
    out = said_by([mpfmi, "info", "--fmi", fmi])
    values = dict(line.split("\t", 1) for line in out.splitlines() if "\t" in line)
    return {key: (value if key == "alphabet" else float(value) if "_gb" in key else int(value))
            for key, value in values.items()}


def part_sequences(destination: Path, database: dict, part: dict):
    """Proteins of one part in file order: the database's packed proteins
    (read through PackedReference; not re-hashed here, the
    builder pinned them), else its prepared FASTA (one line per protein)."""
    if "prepared" in part:
        with (destination / part["prepared"]).open() as source:
            for line in source:
                if not line.startswith(">"):
                    yield line.strip()
        return
    pin = database["protein_pack"]
    path = contained_path(destination.resolve(), pin["path"])
    reference = PackedReference(path, pin["sha256"], tuple(p["id"] for p in database["parts"]),
                                database["record_count"], ReplayLimits())
    for local in range(reference.part_counts(part["id"])[0]):
        yield reference.text(part["id"], local, 0).decode("ascii")


def probe(engine, nodes: Path, sequences, index: Path, scratch: Path, count: int = 20, width: int = 20) -> dict:
    """20-residue pieces of the part's own proteins that end in Y must be found
    with their full length (Kaiju 1.10.3 last-letter bug check, as build_nr_euk).
    The queries are written to scratch, never into the (staged) package."""
    queries = []
    for sequence in sequences:
        position = sequence.rfind("Y")
        if position >= width - 1:
            queries.append(sequence[position - width + 1:position + 1])
            if len(queries) == count:
                break
    with tempfile.TemporaryDirectory(prefix=".probe-", dir=scratch) as folder:
        query_file = Path(folder) / "queries.faa"
        query_file.write_text("".join(f">q{n}\n{q}\n" for n, q in enumerate(queries)))
        result = subprocess.run([str(engine.executable("kaiju")), "-t", str(nodes), "-f", str(index),
                                 # -X: SEG would mask low-complexity probes (unclassified, not the bug)
                                 "-i", str(query_file), "-p", "-a", "mem", "-m", "11", "-X", "-v"],
                                capture_output=True, text=True, check=True)
    lengths = [int(line.split("\t")[3]) if line.startswith("C") else 0 for line in result.stdout.splitlines()]
    return {"queries": len(queries), "all_full_length": len(lengths) == len(queries) and all(n == width for n in lengths),
            "lengths": lengths}


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--fmi", type=Path, required=True)
    cli.add_argument("--nodes", type=Path, required=True)
    cli.add_argument("--names", type=Path, required=True)
    cli.add_argument("--work", type=Path, required=True, help="Folder for the restored FASTA (~1.05 bytes per letter)")
    cli.add_argument("--db-id", type=database_id, required=True)
    cli.add_argument("--runtime", type=Path, help="MetaPool WSL runtime (default: the newest ~/metapool-wsl-runtime-v*)")
    cli.add_argument("--mpfmi", type=Path, help="mpfmi binary (default: build native/fmi_extract/mpfmi.cpp with g++)")
    cli.add_argument("--threads", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    cli.add_argument("--part-letters", type=int, default=PART_LETTERS)
    cli.add_argument("--target-ram-gb", type=float,
                     help="Memory (GiB) of the PC that will run the analyses: the fewest parts that fit it and this "
                          "PC's memory for building (fewer parts = less search work)")
    cli.add_argument("--skip-memory-check", action="store_true")
    args = cli.parse_args()
    # Digests computed while building go to the worker's store: the first job
    # then does not read the whole database again.
    use_hash_store(default_hash_store())

    runtime = args.runtime or next(reversed(complete_runtimes(Path.home())), None)
    if runtime is None:
        sys.exit("No MetaPool runtime in the home folder: install MetaPool first, or give --runtime")
    manifest = json.loads((runtime / "worker-manifest.json").read_text(encoding="utf-8"))
    registry = EngineRegistry(Path(manifest["engines_root"]))
    engine = registry.pin(UPSTREAM)
    destination = runtime / "databases" / args.db_id
    args.work.mkdir(parents=True, exist_ok=True)
    report_path = args.work / f"nr_euk_from_fmi.{args.db_id}.json"
    report = {"schema_version": 1, "fmi": str(args.fmi), "runtime": str(runtime), "db_id": args.db_id,
              "started": time.strftime("%Y-%m-%d %H:%M:%S"), "steps": {}}

    def save():
        report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    mpfmi = args.mpfmi
    if mpfmi is None:  # the packaged tool, else build it with g++
        packaged = packaged_mpfmi(Path(manifest["engines_root"]).parents[1])
        mpfmi = packaged if packaged.exists() else args.work / "mpfmi"
        if not mpfmi.exists():
            log("Building mpfmi (g++)")
            subprocess.run(["g++", "-O2", "-std=c++17", "-pthread", "-o", str(mpfmi),
                            str(ROOT / "native/fmi_extract/mpfmi.cpp")], check=True)

    log("1/5 Reading the index layout")
    try:
        fmi_header(args.fmi, engine.index_format)       # another alphabet would become other proteins
    except (EngineError, OSError) as error:
        sys.exit(f"{args.fmi} cannot be used as a Kaiju index: {error}")
    as_it_was = args.fmi.stat()
    facts = info(mpfmi, args.fmi)
    if (destination / "database.json").exists():        # said now, not after the hours of a restore
        held = json.loads((destination / "database.json").read_text(encoding="utf-8"))["protein_residues"]
        if held != facts["letters"]:
            sys.exit(f"The database {destination} is there already and was built from another index ({held:,} letters, "
                     f"this one has {facts['letters']:,}): choose another --db-id.")
    report["steps"]["info"] = facts
    save()
    log(f"    {facts['proteins']:,} proteins, {facts['letters']:,} letters; restore needs ~{facts['extract_ram_gb']:.0f} GB RAM")
    fasta = args.work / (args.fmi.stem + ".faa")
    done = fasta.with_suffix(".faa.done.json")

    def restored() -> bool:
        # The FASTA belongs to this very .fmi: the same size and time of writing, and the
        # counts of its header; another index with the same name restores again.
        try:
            facts_done = json.loads(done.read_text())
        except (OSError, ValueError):
            return False
        return (fasta.exists() and facts_done.get("bytes") == fasta.stat().st_size
                and facts_done.get("fmi_bytes", as_it_was.st_size) == as_it_was.st_size
                and facts_done.get("fmi_mtime_ns", as_it_was.st_mtime_ns) == as_it_was.st_mtime_ns
                and facts_done.get("proteins", 0) + facts_done.get("empty_skipped", 0) == facts["proteins"]
                and facts_done.get("letters") == facts["letters"])
    if not restored():
        # An earlier restore of this script's left its receipt beside its FASTA. A file of that name without one may be
        # the user's own (it was deleted), so it is not touched.
        try:
            receipt = json.loads(done.read_text())
        except (OSError, ValueError):
            receipt = {}
        if fasta.exists() and receipt.get("bytes") != fasta.stat().st_size:
            sys.exit(f"{fasta} is there already, and this script has no receipt for it. Move it away (or delete it, if "
                     "it is what is left of a stopped restore), or name another --work folder.")
        available = mem_available_gb()
        if not args.skip_memory_check and available < facts["extract_ram_gb"] + 4:
            sys.exit(f"Only {available:.0f} GB RAM available; the restore needs ~{facts['extract_ram_gb']:.0f} GB + 4. "
                     "On Windows give WSL more memory (%UserProfile%\\.wslconfig: [wsl2] memory=230GB), "
                     "then `wsl --shutdown` and start again.")
        # An old receipt must not vouch for a restore that is interrupted now.
        partial = fasta.with_suffix(".faa.partial")     # this script's own name: the FASTA has its name once whole
        fasta.unlink(missing_ok=True)
        done.unlink(missing_ok=True)
        partial.unlink(missing_ok=True)
        log(f"2/5 Restoring the proteins to {fasta} ({args.threads} threads)")
        started = time.monotonic()
        # Proteins without letters (nr_euk 2023 has some) are left out: they never
        # match, are not counted in Kaiju's database length (bwt->len - nseq), and
        # the order of all other proteins stays the same.
        out = said_by([mpfmi, "extract", "--fmi", args.fmi, "--out", partial, "--threads", args.threads, "--skip-empty"])
        now = args.fmi.stat()
        if (now.st_size, now.st_mtime_ns) != (as_it_was.st_size, as_it_was.st_mtime_ns):
            sys.exit(f"{args.fmi} was changed while its proteins were read; run the same command again")
        result = dict(line.split("\t", 1) for line in out.splitlines() if "\t" in line)
        if (int(result["proteins"]) + int(result["empty_skipped"]) != facts["proteins"]
                or int(result["letters"]) != facts["letters"]):
            sys.exit("Restored counts differ from the index header")
        done.write_text(json.dumps({"bytes": partial.stat().st_size, "fmi": str(args.fmi),
                                    "fmi_bytes": now.st_size, "fmi_mtime_ns": now.st_mtime_ns,
                                    "proteins": int(result["proteins"]),
                                    "empty_skipped": int(result["empty_skipped"]),
                                    "letters": int(result["letters"]), "seconds": round(time.monotonic() - started)}))
        partial.replace(fasta)  # after its receipt: a FASTA without one is never this script's
    report["steps"]["extract"] = json.loads(done.read_text())
    save()
    log(f"    restored FASTA: {fasta.stat().st_size / 1e9:.1f} GB")

    parts = max(1, math.ceil(facts["letters"] / args.part_letters))
    if args.target_ram_gb:
        from metapool.database.sizing import GIB, plan_parts
        total = int(Path("/proc/meminfo").read_text().split("MemTotal:")[1].split()[0]) * 1024
        plan = plan_parts(args.fmi.stat().st_size, args.target_ram_gb * GIB, total)
        parts = plan["parts"]
        log(f"    parts for {args.target_ram_gb:.0f} GiB analysis PCs (built here, {total / GIB:.0f} GiB): {parts} of "
            f"~{plan['part_index_gb']:.0f} GB index (search ~{plan['search_ram_gb']:.0f} GB, build "
            f"~{plan['build_ram_gb']:.0f} GB; limited by {plan['limited_by']})")
    if parts > 256:
        sys.exit("More than 256 parts; raise --part-letters")

    def check_package(root: Path, database: dict) -> None:
        # Runs on the staged package before publication, so a database that fails
        # it never appears in the window's list.
        if (database["record_count"] != report["steps"]["extract"]["proteins"]
                or database["protein_residues"] != facts["letters"]):
            raise PackageRefused("The database does not contain exactly the restored proteins: delete "
                                 f"{fasta} and {done}, then run the same command to restore them again")
        log("4/5 Checking every part for the Kaiju last-letter bug")
        probes = {}
        for part in database["parts"]:
            probes[part["id"]] = probe(engine, root / "nodes.dmp", part_sequences(root, database, part),
                                       root / part["index"], args.work)
            if not probes[part["id"]]["all_full_length"]:
                report["steps"]["probe"] = probes
                save()
                raise PackageRefused(f"Part {part['id']} fails the last-letter probe {probes[part['id']]['lengths']}: "
                                     "run again with another --part-letters (docs/kaiju_last_letter_bug.md)")
        report["steps"]["probe"] = probes
        save()

    if not (destination / "database.json").exists():
        # A build interrupted earlier (Ctrl+C, shutdown) left its whole staging
        # (up to the database size); it is never resumed, and a second one would
        # not fit on the disk beside it. Untouched for 30 min = dead.
        for old in sorted((runtime / "databases").glob(f".{args.db_id}.building-*")):
            files = [path for path in old.rglob("*") if path.is_file()]
            if old.is_dir() and not old.is_symlink() and all(time.time() - path.stat().st_mtime > 1800 for path in files):
                size = sum(path.stat().st_size for path in files)
                shutil.rmtree(old)
                log(f"    removed the staging of an interrupted build: {old} ({size / 1e9:.1f} GB)")
        log(f"3/5 Building the MetaPool database {args.db_id}: {parts} parts, {args.threads} threads")
        started = time.monotonic()
        staged = []

        def before_publication(root: Path, database: dict) -> None:
            staged.append(root)
            check_package(root, database)
        try:
            build_database(engine, fasta, args.nodes, destination, args.db_id, parts, threads=args.threads,
                           names=args.names, on_progress=lambda message: log("    " + message),
                           before_publication=before_publication)
        except EngineError as error:
            if not staged or not isinstance(error.__cause__, PackageRefused):
                raise
            # A refused build is never published: its indexes and packed proteins
            # (the size of the database) are of no use; its logs are kept.
            freed = 0
            for name in ("indices", "proteins", "prepared"):
                folder = staged[0] / name
                if folder.is_dir():
                    freed += sum(path.stat().st_size for path in folder.rglob("*") if path.is_file())
                    shutil.rmtree(folder)
            # the build is the disk-saving one; without its state a new run starts afresh.
            (staged[0] / "lean_state.json").unlink(missing_ok=True)
            sys.exit(f"{error.__cause__}. Nothing was published; the refused build's indexes and proteins "
                     f"({freed / 1e9:.1f} GB) were removed from {staged[0]}, its logs are kept there.")
        report["steps"]["build"] = {"parts": parts, "seconds": round(time.monotonic() - started)}
        save()
        database = json.loads((destination / "database.json").read_text(encoding="utf-8"))
    else:
        # Published by an earlier run. Of these very files, or it is another database under the name asked for.
        database = json.loads((destination / "database.json").read_text(encoding="utf-8"))
        for what, path, made_of in (("proteins", fasta, database.get("provenance", {}).get("source_sha256")),
                                    ("nodes.dmp", args.nodes, database["taxonomy"]["sha256"]),
                                    ("names.dmp", args.names, (database.get("names") or {}).get("sha256"))):
            if made_of and made_of != sha256_file(path):
                sys.exit(f"The database {destination} is there already and was built from another file of {what} than "
                         f"{path}: choose another --db-id.")
        try:
            check_package(destination, database)
        except PackageRefused as refusal:
            sys.exit(f"{refusal}. The database {destination} was published by an earlier run: remove it "
                     "(or choose another --db-id) before building again.")
    report["steps"]["database"] = {"path": str(destination), "parts": len(database["parts"]),
                                   "records": database["record_count"], "letters": database["protein_residues"]}
    # The builder hashes some files right after writing them, when a digest is not
    # kept (registry.STABLE_NS); files already in the store are not read again here.
    log("5/5 Pinning every file as a job does (kept in the hash store)")
    started = time.monotonic()
    pin = DatabaseCatalog.pin(destination, engine)
    if pin.protein_pack is not None:
        database_packed_reference(pin.protein_pack, pin.replay_sources[0][1],
                                  tuple(part.part_id for part in pin.parts))
    report["steps"]["pin"] = {"seconds": round(time.monotonic() - started)}
    report["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
    report["database_json_sha256"] = sha256_file(destination / "database.json")
    save()
    log(f"    Done: {destination} ({len(database['parts'])} parts). Report: {report_path}")
    log(f"    The restored FASTA {fasta} is no longer needed by MetaPool and can be deleted.")


if __name__ == "__main__":
    sys.exit(stoppable(main, "Stopped."))
