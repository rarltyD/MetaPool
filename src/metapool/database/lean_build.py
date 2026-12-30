"""Disk-saving database build for databases close to the size of the disk.

The ordinary builder (manager.build_database) keeps the prepared FASTA, writes
every part FASTA at once and keeps them until each index is built: about three
copies of the proteins before the first index. For nr_euk 2026 (~270 G letters)
that alone is ~0.8 TB. Here:

1. the split writes only the packed proteins (manager.split_prepared with
   part_files=False): the same whole-record smallest-residue-total rule (with
   no part in the window where Kaiju 1.10.3 counts wrongly), and each part's
   prepared_sha256 is the digest of the bytes its part file would hold;
2. with release_source the prepared FASTA is removed after the split; it can be
   written again from the pack (packed_reference.restore_prepared_fasta, checked
   by its SHA-256);
3. one part at a time: its FASTA is written again from the pack and must match
   prepared_sha256, kaiju-mkbwt reads it, it is removed before kaiju-mkfmi (which
   reads only .bwt and .sa), and the .bwt/.sa are removed after kaiju-mkfmi.

The published package is the one build_database would publish from the same
FASTA and part count (same parts, records, indexes and packed proteins); only
the provenance says "lean". The staging folder .<db-id>.lean-building is kept on
any failure and a second run with the same inputs continues it: the split and
every finished index are kept. Everything an earlier run left is read again and
checked by its SHA-256 (a power cut may damage a file without changing its
size): a damaged index is built again alone; damaged packed proteins stop the
build. Files are flushed to the disk before the state names them.

Peak disk while the last of N parts is built: pack (~1 byte per letter + ~56
bytes per protein) + the finished indexes + this part's .bwt/.sa (~1.2 bytes per
letter) and .fmi (~1.44).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import threading
from typing import Callable

from metapool.core.files import publish_directory
from metapool.database.methods import write as write_methods
from metapool.engines.kaiju.adapter import KaijuAdapter
from metapool.engines.kaiju.registry import EngineError, EnginePin, _read_sha256, parallel_files, sha256_file
from metapool.kaiju_pins import VERSION as KAIJU_VERSION
from metapool.platform.process import ProcessCancelled, stop_left_behind
from metapool.results.packed_reference import PACKED, PLAIN, write_part_fasta
from .catalog import DatabaseCatalog
from .format import end_of_bwt_refusal, end_of_bwt_report, fmi_header
from .manager import PreparedFormatError, _BuildRunner, _identifier, _json_snapshot, _manifest, split_prepared
from .sizing import GIB, build_room, linux_available_bytes, mkbwt_threads

STATE = "lean_state.json"
BUILD_MODE = "lean-v1"


def native_pack_id(pack_tool) -> str | None:
    """The build ID of the mppack in use, or None for the Python."""
    if pack_tool is None:
        return None
    from .native_pack import BUILD_ID
    return BUILD_ID


def searchable_in_parts(manifest: Path) -> None:
    """A database of several parts is searched through its pack. One the pack's own reader would refuse (a protein
    or a lineage past the bounds it keeps to) could not be searched at all, so the build ends here - before the
    indexes, which take the hours, are built and published for nothing."""
    from metapool.results.packed_reference import ReplayLimits
    bounds, facts = ReplayLimits(), json.loads(Path(manifest).read_text(encoding="utf-8"))
    for name, bound in (("max_protein_residues", bounds.max_protein_residues),
                        ("max_record_bytes", bounds.max_record_bytes),
                        ("max_taxonomy_depth", bounds.max_taxonomy_depth)):
        if facts.get(name, 0) > bound:
            raise EngineError(f"These proteins cannot be searched part by part: {name} is {facts[name]:,}, above "
                              f"the {bound:,} this program keeps to. Build this database as one whole Kaiju index, "
                              "or leave such records out")


def lean_staging(destination: str | Path) -> Path:
    destination = Path(destination).absolute()
    return destination.parent / f".{destination.name}.lean-building"


def _sync(path: Path) -> None:
    """On the disk before the state records it: after a power cut the state never
    names a file whose bytes were still in the page cache. The build runs in Linux;
    on Windows (unit tests) a directory cannot be opened for it."""
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _read_digest(path: Path) -> str:
    """SHA-256 read from the disk now (never a stored digest): the check of files an
    earlier run left, which a power cut may have damaged without changing their size.
    The read pages are dropped: hundreds of GB would otherwise fill the page cache."""
    return _read_sha256(path, drop_cache=True)


def disk_need_bytes(letters: int, records: int, parts: int, residue_encoding: str = PLAIN) -> dict:
    """Disk the lean build needs at its peak (the last part), from sizing facts.
    13-bit residues (PACKED) take 13 bytes per 24 letters instead of 24."""
    residues = letters if residue_encoding == PLAIN else (13 * letters + 23) // 24
    pack = residues + 56 * records  # four 8-byte arrays and a ~24-byte name per protein
    index = 1.44 * letters
    transient = (1.2 + 1.44) * letters / parts
    return {"pack": pack, "indexes": index, "last_part_transient": transient,
            "peak": pack + index * (parts - 1) / parts + transient, "published": pack + index}


def build_database_lean(engine: EnginePin, prepared_fasta: str | Path, nodes: str | Path,
                        destination: str | Path, db_id: str, part_count: int, *, threads: int = 1,
                        names: str | Path | None = None,
                        on_progress: Callable[[str], None] | None = None,
                        memory_budget_mb: int | None = None,
                        release_source: bool = False,
                        execution_context: dict | None = None,
                        source_provenance: dict | None = None,
                        expected_counts: tuple[int, int] | None = None,
                        before_publication: Callable[[Path, dict], None] | None = None,
                        residue_encoding: str = PACKED,
                        cancel_event: threading.Event | None = None,
                        input_receipts: dict | None = None,
                        available_memory: Callable[[], int | None] = linux_available_bytes,
                        pack_tool: str | Path | None = "auto") -> Path:
    """Build and publish like manager.build_database, with the disk use above.

    residue_encoding=PACKED (the default and, the only format of new
    builds; PLAIN stays for resuming a staged build of an earlier version) keeps the
    residues three per 13 bits (packed proteins v2, results/residue_codec.py): ~46 %
    less disk for the pack, the same proteins, parts and indexes.

    source_provenance (e.g. the nr volumes and tables the FASTA came from) is
    kept in the provenance as "source_receipts". expected_counts (records,
    residues) is checked right after the split, before the FASTA is released
    and long before the first index. cancel_event stops the build between steps and
    inside each Kaiju process (the staging is kept: the same call continues it).

    threads is the most kaiju-mkbwt may use. Before each part's mkbwt the threads are
    lowered until the forecast of its peak memory (sizing.mkbwt_peak_bytes) fits the room
    (sizing.build_room): what available_memory() reports now (Linux MemAvailable) less a
    reserve, and no more than memory_budget_mb admits. That budget is also the limit at which
    the runner stops a command, so it admits a forecast with a margin for the forecast's
    error (sizing.budget_room; the reserve is not taken off it). When one thread does
    not fit, the build stops before that index with the memory it needs and the limit that
    binds (on 256 GB, 15 threads ran out of memory after 5.7 hours).

    pack_tool: "auto" takes the pinned mppack beside the engine (database/native_pack.find) for a
    13-bit pack: the split and each part's FASTA in native code, with the same files; None keeps the Python."""
    _identifier(db_id)
    destination = Path(destination).absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Database package already exists; choose a new version ID")
    if destination.name != db_id:
        raise ValueError("The destination folder must be named after the database ID")
    if isinstance(threads, bool) or not isinstance(threads, int) or threads < 1:
        raise ValueError("Builder thread count must be positive")
    if memory_budget_mb is not None and (isinstance(memory_budget_mb, bool) or not isinstance(memory_budget_mb, int)
                                         or memory_budget_mb < 128):
        raise ValueError("Builder memory budget must be at least 128 MiB")
    if residue_encoding not in (PLAIN, PACKED):
        raise ValueError("Unknown residue encoding: " + str(residue_encoding))
    receipts = _json_snapshot(source_provenance, "Source provenance")
    # Receipts of the imported inputs (the Linux worker's import), already checked
    # against the inputs by manager.build_database; kept as given.
    imported = _json_snapshot(input_receipts, "Input receipts")
    context = _json_snapshot(execution_context, "Execution context")
    emit = on_progress or (lambda message: None)
    cancelled = cancel_event if cancel_event is not None else threading.Event()

    def check_cancelled() -> None:
        if cancelled.is_set():
            raise ProcessCancelled("Database building was cancelled")
    prepared_fasta = Path(prepared_fasta).absolute()
    engine.verify()
    if pack_tool == "auto":
        from .native_pack import find
        pack_tool = find(engine) if residue_encoding == PACKED else None
    elif pack_tool is not None and residue_encoding != PACKED:
        raise ValueError("mppack writes and reads 13-bit residues only")
    staging = lean_staging(destination)
    if staging.is_symlink():    # a link in its place would have the build write, and delete, outside the runtime
        raise EngineError(f"The folder {staging.name} of this build is a link, not a folder of its own")
    staging.mkdir(parents=True, exist_ok=True)
    if stop_left_behind(staging):  # of a builder that was killed outright (the callers hold its lock)
        emit("Stopped the programs that an interrupted run of this build had left running")
    state_path = staging / STATE
    identity = {"db_id": db_id, "part_count": part_count, "engine_manifest_sha256": engine.manifest_hash,
                "nodes_sha256": sha256_file(nodes), "names_sha256": sha256_file(names) if names is not None else None}
    if residue_encoding != PLAIN:  # plain builds keep the identity of earlier versions
        identity["residue_encoding"] = residue_encoding
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else None
    if state is not None and state.get("identity") != identity:
        raise EngineError(f"{staging} holds another build (other database ID, part count, engine, taxonomy "
                          "or residue encoding): "
                          "build with the same inputs, give this database another ID, or remove that folder")
    if imported is not None:  # the receipts must name these very inputs
        for role, digest in (("nodes", identity["nodes_sha256"]), ("names", identity["names_sha256"])):
            if (imported.get(role) or {}).get("sha256") != digest:
                raise EngineError(f"{role} input differs from its receipt")
    if state is not None and "split" in state:
        # the packed proteins of an earlier run go into the database: they must be those of the FASTA given now
        source = state["split"]["source"]
        if imported is not None:
            given = (imported.get("prepared_fasta") or {}).get("sha256")
        elif not prepared_fasta.is_file():      # removed after the split (release_source)
            given = source["sha256"]
        elif prepared_fasta.stat().st_size != source["size_bytes"]:
            given = None
        else:
            emit("Checking that the prepared FASTA is the one the earlier run took (SHA-256)")
            given = sha256_file(prepared_fasta)
        if given != source["sha256"]:
            raise EngineError(f"{staging} holds an unfinished build of other proteins ({source['path']}): build with the "
                              "same inputs, give this database another ID, or remove that folder")
    if state is None:
        state = {"schema_version": 1, "build_mode": BUILD_MODE, "identity": identity, "parts_done": {}}

    def save() -> None:
        temporary = state_path.with_name(STATE + ".tmp")
        temporary.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        _sync(temporary)
        temporary.replace(state_path)
        _sync(staging)
    save()
    (staging / "database.json").unlink(missing_ok=True)
    (staging / "build_failure.json").unlink(missing_ok=True)
    try:
        for source, name, digest in ((nodes, "nodes.dmp", identity["nodes_sha256"]),
                                     (names, "names.dmp", identity["names_sha256"])):
            if source is None:
                continue
            target = staging / name
            if not target.exists() or sha256_file(target) != digest:
                shutil.copyfile(source, target)
                if sha256_file(target) != digest:
                    raise EngineError(f"{name} changed while copying")

        split_here = False
        if "split" not in state:
            if not prepared_fasta.is_file():
                raise EngineError(f"The prepared FASTA {prepared_fasta} is missing and the split has not finished")
            for leftover in ("proteins", "split"):  # an interrupted split starts again
                if (staging / leftover).exists():
                    shutil.rmtree(staging / leftover)
            emit("Pinning the prepared proteins")
            # One read: split_prepared asks for the same digest of the unchanged file.
            source = {"path": str(prepared_fasta), "sha256": sha256_file(prepared_fasta),
                      "size_bytes": prepared_fasta.stat().st_size}
            if imported is not None and (imported.get("prepared_fasta") or {}).get("sha256") != source["sha256"]:
                raise EngineError("Prepared protein input changed before splitting")
            emit("Distributing whole protein records (packed proteins only"
                 + (", in native code)" if pack_tool is not None else ")"))
            try:
                split = split_prepared(prepared_fasta, staging / "nodes.dmp", staging / "split", part_count,
                                       check_cancelled=check_cancelled, pack=staging / "proteins", part_files=False,
                                       residue_encoding=residue_encoding, pack_tool=pack_tool, on_progress=emit)
            except BaseException:
                for leftover in ("proteins", "split"):  # a refused split leaves no half pack
                    shutil.rmtree(staging / leftover, ignore_errors=True)
                raise
            if (split["source_sha256"] != source["sha256"]
                    or prepared_fasta.stat().st_size != source["size_bytes"]):
                shutil.rmtree(staging / "proteins", ignore_errors=True)
                raise EngineError("Prepared protein input changed before splitting")
            if expected_counts is not None and (split["record_count"], split["protein_residues"]) != tuple(expected_counts):
                shutil.rmtree(staging / "proteins", ignore_errors=True)
                raise EngineError(f"The prepared FASTA holds {split['record_count']} proteins and "
                                  f"{split['protein_residues']} letters, not the expected "
                                  f"{expected_counts[0]} and {expected_counts[1]}: it is incomplete or damaged")
            (staging / "split").rmdir()
            for path in (staging / "proteins").iterdir():
                _sync(path)
            _sync(staging / "proteins")
            split_here = True
            state["split"] = {"source": source, "record_count": split["record_count"],
                              "protein_residues": split["protein_residues"], "parts": split["parts"],
                              "partition_rule": split["partition_rule"],
                              "pack_manifest_sha256": sha256_file(staging / "proteins" / "manifest.json"),
                              "split_tool": split.get("split_tool")}
            save()
        split = state["split"]
        if len(split["parts"]) > 1:
            searchable_in_parts(staging / "proteins" / "manifest.json")
        whole = end_of_bwt_report(split["parts"])
        if whole["parts_in_window"]:  # a split staged by an earlier version
            part = whole["parts_in_window"][0]
            raise EngineError(end_of_bwt_refusal(part, whole["part_bwt_lengths"][part])
                              + f". This split was staged by an earlier version: remove {staging} and build again")
        if split_here and whole["whole_index_in_window"]:
            emit(f"Note: one whole Kaiju index of these proteins would have BWT length "
                 f"{whole['whole_index_bwt_length']:,}, where Kaiju {KAIJU_VERSION} counts the last letter wrongly "
                 "(docs/kaiju_last_letter_bug.md): plain Kaiju on such a whole index is not a correct reference. "
                 "The parts are outside that window")
        if _read_digest(staging / "proteins" / "manifest.json") != split["pack_manifest_sha256"]:
            raise EngineError(f"The packed proteins in {staging} changed since the split")
        if not split_here:  # left by an earlier run: every packed file is read again
            emit("Checking the packed proteins of the earlier run (SHA-256)")
            pack = json.loads((staging / "proteins" / "manifest.json").read_text(encoding="utf-8"))
            digests = parallel_files(_read_digest, [staging / "proteins" / pin["path"] for pin in pack["files"]])
            for pin, digest in zip(pack["files"], digests):
                if digest != pin["sha256"]:
                    raise EngineError(f"The packed file {pin['path']} in {staging} is damaged (a power cut?). "
                                      "It cannot be repaired: remove that folder and prepare the proteins again"
                                      + ("" if prepared_fasta.is_file() else " (their FASTA was removed after the split)"))
        if release_source and (prepared_fasta.is_file() or not state.get("source_released")):
            if prepared_fasta.is_file():    # read just now: it is the split's own
                prepared_fasta.unlink()
                emit(f"Removed the prepared FASTA {prepared_fasta} (it can be written again from the packed proteins)")
            state["source_released"] = True
            save()

        runner = _BuildRunner(staging / "commands.jsonl", cancel_event=cancelled, memory_limit_mb=memory_budget_mb)
        adapter = KaijuAdapter(engine, runner)
        parts = []
        for part in split["parts"]:
            check_cancelled()
            part_id = part["id"]
            prefix = staging / "indices" / part_id
            index = Path(str(prefix) + ".fmi")
            done = state["parts_done"].get(part_id)
            if done is not None:
                emit(f"Index {part_id} was built by an earlier run: checking it (SHA-256)")
                if (not index.is_file() or index.stat().st_size != done["bytes"]
                        or _read_digest(index) != done["sha256"]):
                    # Missing or damaged (a power cut while it was written): only this part is built again.
                    index.unlink(missing_ok=True)
                    del state["parts_done"][part_id]
                    save()
                    emit(f"Index {part_id} is missing or damaged: building it again")
                    done = None
            if done is None:
                for suffix in (".bwt", ".sa", ".fmi"):  # an interrupted index starts again
                    Path(str(prefix) + suffix).unlink(missing_ok=True)
                fasta = staging / "prepared" / f"{part_id}.faa"
                fasta.parent.mkdir(exist_ok=True)
                emit(f"Writing the proteins of {part_id} from the packed proteins")
                if pack_tool is not None:
                    from .native_pack import part_fasta
                    written = part_fasta(Path(pack_tool), staging / "proteins", part_id, fasta, check_cancelled)
                else:
                    written = write_part_fasta(staging / "proteins", part_id, fasta)
                if written["sha256"] != part["prepared_sha256"] or written["records"] != part["record_count"]:
                    fasta.unlink(missing_ok=True)
                    raise EngineError(f"The proteins of {part_id} written from the pack differ from the split")
                # the budget caps the room with its margin; the reserve comes out of Linux's free memory
                available = available_memory()
                budget = memory_budget_mb * 1024 ** 2 if memory_budget_mb is not None else None
                room = build_room(available, budget)
                try:
                    part_threads, forecast = mkbwt_threads(part["protein_residues"], written["bytes"],
                                                           part["record_count"], threads, available,
                                                           budget_bytes=budget)
                except ValueError as error:  # it names the limit and what to do
                    fasta.unlink(missing_ok=True)
                    raise EngineError(f"Index {part_id} ({part['protein_residues']:,} letters) {error}") from error
                if part_threads < threads:
                    emit(f"Index {part_id}: {threads} threads would need more memory than the "
                         f"{room / GIB:.1f} GiB available; using {part_threads} threads "
                         f"(forecast ~{forecast / GIB:.1f} GiB)")
                emit(f"Building index {part_id} ({part_threads} threads"
                     + (f", forecast ~{forecast / GIB:.1f} GiB of {room / GIB:.1f} GiB" if room is not None else "")
                     + ")")
                try:
                    built = adapter.build_index(proteins=fasta, prefix=prefix, log_prefix=staging / "logs" / part_id,
                                                threads=part_threads,
                                                allocation_bytes=written["bytes"] + 10 * part["record_count"] + 20,
                                                # a record is «>name», one line of letters and two line ends
                                                contents=(part["record_count"], part["protein_residues"],
                                                          written["bytes"] - part["protein_residues"]
                                                          - 3 * part["record_count"]),
                                                after_mkbwt=lambda path=fasta: path.unlink())
                except BaseException:
                    for suffix in (".bwt", ".sa", ".fmi"):  # nothing of a failed index stays on the disk
                        Path(str(prefix) + suffix).unlink(missing_ok=True)
                    raise
                finally:
                    fasta.unlink(missing_ok=True)
                if built != index:
                    raise EngineError("Builder produced an unexpected index path")
                header = fmi_header(index, engine.index_format)
                if header != {key: part[key] for key in header}:
                    raise EngineError("Built index does not contain exactly its assigned records")
                _sync(index)
                _sync(index.parent)
                done = {"sha256": sha256_file(index), "bytes": index.stat().st_size,
                        "mkbwt_threads": part_threads, "mkbwt_forecast_bytes": forecast,
                        "available_bytes": available, "room_bytes": room}
                state["parts_done"][part_id] = done
                save()
            source = {key: value for key, value in part.items() if key not in {"prepared", "prepared_sha256"}}
            parts.append({**source, "index": index.relative_to(staging).as_posix(),
                          "sha256": done["sha256"], "bytes": done["bytes"]})
        if (staging / "prepared").is_dir() and not any((staging / "prepared").iterdir()):
            (staging / "prepared").rmdir()
        def verify_inputs() -> None:
            """The engine and the taxonomy are still the pinned ones (the proteins are
            built from the pack, checked by its SHA-256, not from the FASTA)."""
            engine.verify()
            for source, role in ((nodes, "nodes"), (names, "names")):
                if source is not None and sha256_file(source) != identity[role + "_sha256"]:
                    raise EngineError(f"{role} input changed during building")
        verify_inputs()
        provenance = {"kind": "local-prepared-proteins", "build_mode": BUILD_MODE,
                      "source_sha256": split["source"]["sha256"],
                      "source_pins": {"prepared_fasta": split["source"],
                                      "nodes": {"sha256": identity["nodes_sha256"]},
                                      "names": {"sha256": identity["names_sha256"]} if names is not None else None},
                      "source_released_after_split": bool(state.get("source_released")),
                      "partition_rule": split["partition_rule"],
                      "residue_encoding": residue_encoding,
                      "index_record_order": "prepared-file-order",
                      "part_files": "written again from the packed proteins, checked by prepared SHA-256",
                      # mppack's split (native code) or the Python's; the same files either way
                      "split_tool": split.get("split_tool"),
                      "part_files_tool": native_pack_id(pack_tool),
                      "builder_threads": threads,
                      "builder_memory_budget_mb": memory_budget_mb,
                      # the threads each part's kaiju-mkbwt got (lowered for memory)
                      "mkbwt_threads_by_part": {key: value.get("mkbwt_threads")
                                                for key, value in state["parts_done"].items()},
                      "command_log": "commands.jsonl"}
        if receipts is not None:
            provenance["source_receipts"] = receipts
        if imported is not None:
            provenance["input_receipts"] = imported
        manifest = _manifest(staging, db_id, engine, parts, record_count=split["record_count"],
                             protein_residues=split["protein_residues"], names=names is not None,
                             provenance=provenance, execution_context=context,
                             protein_pack={"path": "proteins/manifest.json", "sha256": split["pack_manifest_sha256"]})
        (staging / "database.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
                                               encoding="utf-8")
        emit("Pinning the staged database")
        package_pin = DatabaseCatalog.pin(staging, engine)
        if before_publication is not None:
            before_publication(staging, manifest)
        package_pin.verify(engine)
        check_cancelled()
        # The state stays in the staging until the rename is done: a power cut
        # before it leaves a build the same command continues.
        _sync(staging / "database.json")
        write_methods(staging)  # which methods the database is for
        _sync(staging)

        def check_publication() -> None:  # right before the rename (and between its retries)
            verify_inputs()
            package_pin.verify(engine)
            check_cancelled()
        publish_directory(staging, destination, check_cancelled=check_publication)
    except Exception as error:
        if isinstance(error, PreparedFormatError) and "split" not in state:
            # Nothing of this build is of use: the FASTA must be prepared first.
            shutil.rmtree(staging, ignore_errors=True)
            raise EngineError(str(error)) from error
        try:
            (staging / "database.json").unlink(missing_ok=True)
            (staging / "build_failure.json").write_text(json.dumps({"ready": False, "error": str(error)},
                                                                   ensure_ascii=False), encoding="utf-8")
        except OSError:  # a full or read-only disk: the build's own error is the one to show
            pass
        if isinstance(error, ProcessCancelled):
            raise ProcessCancelled("Database building was cancelled") from error
        raise EngineError(f"Database build failed: {error}. The staging {staging} is kept: the same command "
                          "continues it") from error
    # Publication is the completion boundary: nothing below can fail the build.
    try:
        _sync(destination.parent)
        (destination / STATE).unlink(missing_ok=True)
        emit("Database ready; equivalence of a partitioned analysis is not certified")
    except Exception:
        pass
    return destination
