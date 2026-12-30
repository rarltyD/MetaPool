"""MEM v2 stages of an all-parts MEM job (docs/mem_v2_design.md).

Pass 1 (kaiju -W) runs once per part; its small output is folded at once into
the running maximum (mpmem fold) and removed. mpmem decide replays stock
classify_length/greedyExact on the global lengths and writes one request file
for all parts. Pass 2 (kaiju -Q) lists, per part, the first occurrence of each
taxon of the final matches; mpmem collect merges them in suffix order (at most
21 taxa), and mpmem answer writes the Kaiju-format classification. No protein
reference database (SQLite) and no exhaustive occurrence stream is needed.

Every stage has a checkpoint with a SHA-256 pin, so an interrupted job resumes
after its last finished part.

Within each pass several parts are searched at once when the memory
limit allows (runtime/parallel_parts.py); fold and collect still take the parts
strictly in order, so the result does not depend on how many ran together.

One pass per part: with the v2 lengths build (kaiju -W -Y) and mpmem v5, pass 1
also lists each object's longest local matches in every part, mpmem single-fold keeps
those of the parts that reach the running maximum, and single-decide writes the listing:
each part's index is loaded once. The answers are the same (docs/mem_v2_design.md,
«One pass per part»); a runtime without both keeps the two passes.

While a part is searched in pass 1, the next part's index is read into free memory
(runtime/read_ahead.py), once Kaiju has said that its own index is loaded. With the v3
lengths build, which reads its index in place (mapped), a part keeps its pages while it is
searched, and they are dropped once its search has ended when the database does not fit in memory.
"""
from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
import re
import subprocess

from metapool.core.models import RunState
from metapool.engines.kaiju.adapter import mem_single_pass
from metapool.engines.kaiju.registry import sha256_file
from .parallel_parts import compact, parts_at_once, sliding_window, thread_shares
from .read_ahead import PartReadAhead
from .store import JobError, atomic_json, fsync_paths

PROTOCOL = "kaiju-mem-lengths-v1"
SINGLE_PROTOCOL = "kaiju-mem-lengths-v2"
# mpmem builds with single-fold and single-decide; v6: the pack read page by page when it does not fit
# in memory; v7: a disk read error, a cut row or a damaged offset is an error
SINGLE_PASS_BUILDS = frozenset({"mpmem-v5-linux-ubuntu24-v1", "mpmem-v6-linux-ubuntu24-v1",
                                "mpmem-v7-linux-ubuntu24-v1", "mpmem-v7-linux-ubuntu24-v2"})
# What the single pass writes into its folder: only these go when its checkpoint is damaged
SINGLE_FILES = re.compile(r"pass1\.[0-9]+\.(json|tsv)|state\.[0-9]+\.bin|decide\.json|decisions\.bin|listing\.bin"
                          r"|classification\.tsv")


def single_pass_supported(engine, package) -> bool:
    """The engine lists candidates in pass 1 (-W -Y) and the pinned mpmem folds them."""
    return mem_single_pass(engine) and package is not None and Path(package.root).name in SINGLE_PASS_BUILDS


def _last_done(folder: Path, stage: str, total: int) -> int:
    """Number of the last part with a checkpoint for this stage (0 if none).
    Earlier states are folded into the later ones and removed, so only the
    last checkpoint is verified on resume."""
    last = 0
    for number in range(1, total + 1):
        if (folder / f"{stage}.{number:06d}.json").exists():
            last = number
    return last


def _verify_own(controller, pin: dict, own: Path, label: str) -> None:
    """The pinned file, which must be `own`: the file the pin names is checked, the file at `own` is read, so a
    checkpoint copied from another job would pass while its state is never looked at."""
    if Path(pin["path"]).resolve() != own.resolve():
        raise JobError(f"The checkpoint of {label} names a file of another job")
    controller._verify_file(pin, label)


def _done(controller, checkpoint: Path, part_id: str, key: str, own: Path, protocol: str = PROTOCOL) -> dict:
    """The checkpoint of the last part done, which `_last_done` has just found. A file gone between the two looks
    stops the job (OSError, as any read error does): taken for «no part done», the pass would start at the next
    part and fold it as the first, and the parts before it would be left out of the answer."""
    data = json.loads(checkpoint.read_text(encoding="utf-8"))
    if (not isinstance(data, dict) or data.get("schema_version") != 1 or data.get("protocol") != protocol
            or data.get("part_id") != part_id or not isinstance(data.get(key), dict)):
        raise JobError("MEM v2 checkpoint belongs to another stage or protocol")
    _verify_own(controller, data[key], own, f"MEM v2 {key} after part {part_id}")
    return data


def _decided(controller, mark: Path, pins: dict, files: dict[str, Path]) -> bool:
    """The decide checkpoint is reused only when it is a record of this protocol and state whose files are
    intact; anything else (missing, damaged, empty, `{}`, another state) means deciding again."""
    try:
        data = json.loads(mark.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or any(data.get(key) != value for key, value in pins.items()):
            return False
        for name, own in files.items():
            _verify_own(controller, data[name], own, f"MEM v2 {name}")
        return True
    except (OSError, JobError, KeyError, TypeError, ValueError):
        return False


def _publish_checkpoint(path: Path, value: dict) -> None:
    """The checkpoint JSON and its folder on the disk before the state it supersedes is removed
    (atomic_json syncs the file, not the rename)."""
    atomic_json(path, value)
    fsync_paths([path])


def run_mem_v2(controller, run_id: str, run: Path, work: Path, spec, database, adapter, prepared: dict) -> Path:
    package = controller.mem_v2
    if package is None:
        raise JobError("This runtime has no pinned MEM v2 coordinator (mpmem)")
    package.verify()
    tool = str(package.root / "bin/mpmem")
    runner = adapter.runner
    single = single_pass_supported(adapter.engine, package)
    folder = work / ("mem-single" if single else "mem-v2")  # never one protocol's files read by the other
    folder.mkdir(exist_ok=True)
    logs = run / "logs"
    parts = database.parts

    def mpmem(label: str, *args: str) -> None:
        controller._check_cancelled()
        stderr = logs / f"mem2-{label}.stderr.log"
        try:
            runner.run([tool, *args], cwd=folder, stdout=logs / f"mem2-{label}.stdout.log", stderr=stderr)
        except subprocess.CalledProcessError as error:
            # what mpmem refuses it says in its own words (a part whose places are not its proteins', a word of
            # too many places, a file cut or changed): they reach the window instead of a bare exit status.
            said = stderr.read_bytes()[-2000:].decode("utf-8", "replace").strip() if stderr.is_file() else ""
            raise JobError(f"mpmem {args[0] if args else label} ended with {error.returncode}"
                           + (f": {said}" if said else "")) from error

    # mpmem v6 chooses how it reads the packed proteins by the free memory (PackReads,
    # native/common/packed_residues.hpp); the checks force "windows" or "pages". The answers are the same.
    forced_reads = os.environ.get("METAPOOL_PACK_READS")
    pack_reads = ["--pack-reads", forced_reads] if forced_reads else []

    # Packed proteins of every part (residues, offsets, global ordinals) for tail
    # comparison: the same files Greedy reads (results/packed_reference.py), the
    # database's own pack or one cache shared by both modes. <part>.seq (or 13-bit .r13)/.off/.ord
    # have the layout of mpmem pack (residues upper-cased, 20 amino acids only).
    reference = controller._protein_reference(database)  # 13-bit packs: tool checked by JobController.execute
    packs = [str(reference.folder / part.part_id) for part in parts]

    reads1 = prepared["files"]["reads1"]["path"]
    reads2 = prepared["files"].get("reads2", {}).get("path")
    total = len(parts)
    parallel = parallel_parts(spec, database)
    threads = thread_shares(spec.profile.threads, parallel)
    if parallel > 1:
        each = str(min(threads)) if min(threads) == max(threads) else f"{min(threads)}–{max(threads)}"
        controller._emit(run_id, RunState.RUNNING, 0,
                         f"MEM v2: {parallel} parts in memory at once, {each} CPU threads each")
    stop_running = getattr(runner, "stop_running", lambda: None)

    def profile(count: int):
        return dataclasses.replace(spec.profile, threads=count)

    def check_pin(number: int) -> None:
        part = parts[number - 1]
        if sha256_file(part.index) != part.sha256:
            raise JobError(f"Pinned database part {part.part_id} changed")

    def log_prefix(stage: str, number: int) -> Path:
        return logs / f"mem2-{stage}-{number:06d}"

    def read_ahead(stage: str) -> PartReadAhead:
        # the next part read once Kaiju's -v log says this part's index is loaded (runtime/read_ahead.py);
        # an engine that maps its index keeps its own pages, and a finished part's are dropped
        return PartReadAhead([part.index for part in parts],
                             lambda number: Path(f"{log_prefix(stage, number)}.stderr.log"),
                             logs / "mem2-read-ahead.jsonl", stage,
                             in_place=getattr(adapter, "index_in_place", False) is True)

    def start_part(ahead: PartReadAhead | None, number: int, *, disk: bool) -> None:
        controller._check_cancelled()
        if disk:
            controller._disk_check(work)
        if ahead is not None:
            ahead.start(number)

    def reporter(stage: str, done_before: int, completed):
        shown = [None]

        def progress(running: list[int], merged: int) -> None:
            done = done_before + merged
            if parallel == 1:
                if not running:
                    return
                message = f"MEM v2 pass {stage}: part {running[0]} of {total}"
            else:
                message = (f"MEM v2 pass {stage}: {len(running)} parts in memory ({compact(running)}), "
                           f"{done} of {total} done")
            if message != shown[0]:
                shown[0] = message
                controller._emit(run_id, RunState.RUNNING, completed(done), message)
        return progress

    if single:
        # one pass per part. kaiju -W -Y lists each object's longest local matches with the
        # lengths; single-fold checks them against the part's own lengths and keeps those of the parts
        # tied at the running maximum; single-decide replays classify_length (checking that its best is
        # the largest local best) and writes the decisions and the listing that answer reads.
        objects, min_length, joined = str(prepared["objects"]), str(spec.profile.min_length), ",".join(packs)
        held = {"state": None, "pin": None}
        resumed = _last_done(folder, "pass1", total)
        if resumed:
            part = parts[resumed - 1]
            try:
                own = folder / f"state.{resumed:06d}.bin"
                data = _done(controller, folder / f"pass1.{resumed:06d}.json", part.part_id, "state", own, SINGLE_PROTOCOL)
                held["state"], held["pin"] = own, data["state"]
            except (JobError, KeyError, TypeError, ValueError):
                # Proven damaged: the pass starts again from the first part rather than
                # trusting the state or stopping the job; nothing of the earlier run is used. A missing or
                # changed state is a JobError here. A read error (OSError) is not proof of damage: it stops
                # the job and the folded parts stay for the next resume.
                for stale in folder.iterdir():
                    if SINGLE_FILES.fullmatch(stale.name) and (stale.is_file() or stale.is_symlink()):
                        stale.unlink()
                resumed = 0

        def search(number: int, count: int) -> None:
            check_pin(number)
            output = folder / f"pass1.{number:06d}.tsv"
            output.unlink(missing_ok=True)
            adapter.run_partition(index=parts[number - 1].index, nodes=database.taxonomy, reads=reads1,
                                  reads2=reads2, output=output, profile=profile(count),
                                  log_prefix=log_prefix("pass1", number), mem_v2_pass="single")

        def fold_single(number: int) -> None:
            part, state = parts[number - 1], held["state"]
            output = folder / f"pass1.{number:06d}.tsv"
            target = folder / f"state.{number:06d}.bin"
            target.unlink(missing_ok=True)
            mpmem(f"single-fold-{number:06d}", "single-fold", "--pass1", str(output), "--out", str(target),
                  "--packs", joined, "--part", str(number - 1), "--min-length", min_length, "--objects", objects,
                  *pack_reads, *(["--state", str(state)] if state else []))
            output.unlink()
            fsync_paths([target])  # before the previous state is removed
            pin = controller._file_pin(target)
            _publish_checkpoint(folder / f"pass1.{number:06d}.json", {"schema_version": 1, "protocol": SINGLE_PROTOCOL,
                                                                       "part_id": part.part_id, "state": pin})
            if state is not None:
                state.unlink(missing_ok=True)  # superseded by the new state
            held["state"], held["pin"] = target, pin

        with read_ahead("pass1") as ahead:
            sliding_window(list(range(resumed + 1, total + 1)), parallel, spec.profile.threads,
                           search=ahead.searching(search), merge=fold_single,
                           before_start=lambda number: start_part(ahead, number, disk=True),
                           progress=reporter("1", resumed, lambda done: done), check=controller._check_cancelled,
                           stop_running=stop_running)
        state = held["state"]
        decisions, listing = folder / "decisions.bin", folder / "listing.bin"
        decide_mark = folder / "decide.json"
        # the decisions of this very state only (a state folded again is decided again)
        if not _decided(controller, decide_mark, {"protocol": SINGLE_PROTOCOL, "state": held["pin"]},
                        {"decisions": decisions, "listing": listing}):
            controller._emit(run_id, RunState.RUNNING, total, "MEM v2: choosing the final matches")
            mpmem("single-decide", "single-decide", "--state", str(state), "--decisions", str(decisions),
                  "--listing", str(listing), "--min-length", min_length, "--objects", objects)
            fsync_paths([decisions, listing])
            _publish_checkpoint(decide_mark, {"protocol": SINGLE_PROTOCOL, "state": held["pin"],
                                              "decisions": controller._file_pin(decisions),
                                              "listing": controller._file_pin(listing)})
        result = folder / "classification.tsv"
        result.unlink(missing_ok=True)
        mpmem("answer", "answer", "--decisions", str(decisions), "--listing", str(listing),
              "--nodes", str(database.taxonomy), "--out", str(result), "--objects", objects)
        return result

    # Pass 1: lengths per part, folded in part order into the running maximum.
    held = {"state": None}
    resumed = _last_done(folder, "pass1", total)
    if resumed:
        part, own = parts[resumed - 1], folder / f"state.{resumed:06d}.bin"
        if _done(controller, folder / f"pass1.{resumed:06d}.json", part.part_id, "state", own):
            held["state"] = own

    def search1(number: int, count: int) -> None:
        check_pin(number)
        output = folder / f"pass1.{number:06d}.tsv"
        output.unlink(missing_ok=True)
        adapter.run_partition(index=parts[number - 1].index, nodes=database.taxonomy, reads=reads1, reads2=reads2,
                              output=output, profile=profile(count),
                              log_prefix=log_prefix("pass1", number), mem_v2_pass="lengths")

    def fold(number: int) -> None:
        part, state = parts[number - 1], held["state"]
        output = folder / f"pass1.{number:06d}.tsv"
        target = folder / f"state.{number:06d}.bin"
        target.unlink(missing_ok=True)
        # --objects (mpmem v5+; decide and answer v7+; earlier builds pass it by): a file cut after a whole object
        # is refused
        mpmem(f"fold-{number:06d}", "fold", "--pass1", str(output), "--out", str(target),
              "--objects", str(prepared["objects"]), *(["--state", str(state)] if state else []))
        output.unlink()
        fsync_paths([target])  # before the previous state is removed
        _publish_checkpoint(folder / f"pass1.{number:06d}.json", {"schema_version": 1, "protocol": PROTOCOL,
                                                           "part_id": part.part_id,
                                                           "state": controller._file_pin(target)})
        if state is not None:
            state.unlink(missing_ok=True)  # superseded by the new maximum
        held["state"] = target

    with read_ahead("pass1") as ahead:
        sliding_window(list(range(resumed + 1, total + 1)), parallel, spec.profile.threads,
                       search=ahead.searching(search1), merge=fold,
                       before_start=lambda number: start_part(ahead, number, disk=True),
                       progress=reporter("1", resumed, lambda done: done), check=controller._check_cancelled,
                       stop_running=stop_running)
    state = held["state"]

    decisions, requests = folder / "decisions.bin", folder / "requests.tsv"
    decide_mark = folder / "decide.json"
    # a decide.json of `{}` or another value skipped both the check and the decision
    if not _decided(controller, decide_mark, {}, {"decisions": decisions, "requests": requests}):
        controller._emit(run_id, RunState.RUNNING, total, "MEM v2: choosing the final matches")
        mpmem("decide", "decide", "--state", str(state), "--decisions", str(decisions), "--requests", str(requests),
              "--min-length", str(spec.profile.min_length), "--objects", str(prepared["objects"]))
        fsync_paths([decisions, requests])
        _publish_checkpoint(decide_mark, {"decisions": controller._file_pin(decisions),
                                  "requests": controller._file_pin(requests)})

    # Pass 2: first occurrences per part, collected in part (suffix) order.
    held["listing"] = None
    resumed = _last_done(folder, "pass2", total)
    if resumed:
        part, own = parts[resumed - 1], folder / f"listing.{resumed:06d}.bin"
        if _done(controller, folder / f"pass2.{resumed:06d}.json", part.part_id, "listing", own):
            held["listing"] = own

    def search2(number: int, count: int) -> None:
        check_pin(number)
        answers = folder / f"pass2.{number:06d}.tsv"
        answers.unlink(missing_ok=True)
        adapter.run_partition(index=parts[number - 1].index, nodes=database.taxonomy, reads=requests, output=answers,
                              profile=profile(count), log_prefix=log_prefix("pass2", number),
                              mem_v2_pass="listing")

    def collect(number: int) -> None:
        part, listing = parts[number - 1], held["listing"]
        answers = folder / f"pass2.{number:06d}.tsv"
        target = folder / f"listing.{number:06d}.bin"
        target.unlink(missing_ok=True)
        mpmem(f"collect-{number:06d}", "collect", "--packs", ",".join(packs), "--part", str(number - 1),
              "--requests", str(requests), "--answers", str(answers), "--out", str(target),
              *pack_reads, *(["--listing", str(listing)] if listing else []))
        answers.unlink()
        fsync_paths([target])
        _publish_checkpoint(folder / f"pass2.{number:06d}.json", {"schema_version": 1, "protocol": PROTOCOL,
                                                           "part_id": part.part_id,
                                                           "listing": controller._file_pin(target)})
        if listing is not None:
            listing.unlink(missing_ok=True)
        held["listing"] = target

    # kaiju -Q writes no «Start classification» line, so pass 2 reads nothing ahead (posix_fadvise(WILLNEED)
    # would read 8 MiB of the next part on WSL): no part is started on the read-ahead. With an engine that reads its index in place (the v3 build beside an mpmem older than v5)
    # a part's pages are still dropped once its search has ended, when the database does not fit.
    with read_ahead("pass2") as ahead:
        sliding_window(list(range(resumed + 1, total + 1)), parallel, spec.profile.threads,
                       search=ahead.searching(search2), merge=collect,
                       before_start=lambda number: start_part(None, number, disk=False),
                       progress=reporter("2", resumed, lambda done: done), check=controller._check_cancelled,
                       stop_running=stop_running)
    listing = held["listing"]

    result = folder / "classification.tsv"
    result.unlink(missing_ok=True)
    mpmem("answer", "answer", "--decisions", str(decisions), "--listing", str(listing),
          "--nodes", str(database.taxonomy), "--out", str(result), "--objects", str(prepared["objects"]))
    return result


def parallel_parts(spec, database) -> int:
    """Parts searched at once for this job: memory limit, threads and parts."""
    from metapool.results.greedy_replay import part_memory_mb
    nodes = Path(database.taxonomy).stat().st_size
    need = max(part_memory_mb(Path(part.index).stat().st_size, nodes) for part in database.parts)
    return parts_at_once(spec.memory_budget_mb, need, spec.profile.threads, len(database.parts))
