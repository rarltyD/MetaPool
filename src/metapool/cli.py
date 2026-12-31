"""MetaPool on the command line: the analyses of the window, without the window.

Runs inside the MetaPool Linux system (WSL, or a Linux with an installed MetaPool
runtime) with the runtime's own Python; on Windows `tools\\MetaPool-cli.cmd` starts it.
It uses what the window's worker uses: the pinned runtime (engines, tools,
databases, run history) and the same job code, so a job gives the same result.

  metapool info                         the runtime, its builds and memory
  metapool databases                    databases of the runtime
  metapool run --db ID -1 reads.fq[.gz] [-2 mates.fq[.gz]] --out FOLDER
               [--mode mem|greedy] [--threads N] [--ram GiB] [--name TEXT]
               (several -1/-2 or --samples table.tsv: one batch, one pass over every part)
  metapool resume RUN --out FOLDER      continue a stopped analysis (finished parts are kept)
  metapool export RUN --out FOLDER      save the results folder of a finished analysis again
  metapool runs                         analyses of the runtime (the window's history too)
  metapool compare --run RUN --kaiju-out other.out   a result against another Kaiju output
  metapool trim -1 R1 [-2 R2] --out FOLDER   cut the adapters and poor ends off reads (metapool trim --help)

Paths may be Windows paths (C:\\folder\\file): they are read as /mnt/c/folder/file.
The runtime: --runtime, else the environment variable METAPOOL_RUNTIME, else the newest
~/metapool-wsl-runtime-v* of this Linux user.
Exit status: 0 done, 1 failed, 2 refused before starting, 3 `compare` found
differences, 130 stopped (Ctrl+C, `kill` or a closed terminal without nohup: the job is
cancelled as by the window's Stop).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time

from metapool import __version__
from metapool import display_version as shown_version
from metapool.core.files import file_marks
from metapool.core.models import KaijuProfile
from metapool.runtime.selection import auto_build, complete_runtimes

EXIT_FAILED, EXIT_REFUSED, EXIT_DIFFERENT, EXIT_STOPPED = 1, 2, 3, 130


class Refused(Exception):
    """Nothing was started; the message says why."""


def linux_path(text: str) -> Path:
    """A path as typed on Windows (C:\\dir\\file, C:/dir/file) -> /mnt/c/dir/file."""
    found = re.fullmatch(r"([A-Za-z]):[\\/](.*)", text)
    if found:
        return Path(f"/mnt/{found[1].lower()}/" + found[2].replace("\\", "/"))
    return Path(text)


def display_version() -> str:
    return shown_version(__version__)


def newest_runtime(home: Path) -> Path:
    found = complete_runtimes(home)
    if not found:
        raise Refused(f"No MetaPool runtime in {home} (metapool-wsl-runtime-v*): install MetaPool or give --runtime")
    return found[-1]


def default_runtime() -> Path:
    """The runtime when --runtime is not given: METAPOOL_RUNTIME (a runtime in any folder, for a
    server or a conda install), else the newest ~/metapool-wsl-runtime-v*."""
    chosen = os.environ.get("METAPOOL_RUNTIME", "").strip()
    return linux_path(chosen) if chosen else newest_runtime(Path.home())


def open_service(runtime: Path | None):
    """The worker's own service object for the runtime, pinned by its manifest as it is on the disk."""
    from metapool.engines.kaiju.registry import default_hash_store, sha256_file, use_hash_store
    from metapool.runtime.wsl_worker import RuntimePin, WorkerError, WorkerService
    root = runtime or default_runtime()
    if not (root / "worker-manifest.json").is_file():
        raise Refused(f"{root} is not a MetaPool runtime (no worker-manifest.json)")
    try:
        pin = RuntimePin(root, sha256_file(root / "worker-manifest.json"))
    except WorkerError as error:
        raise Refused(f"{root}: {error} (run as the Linux user MetaPool was installed for)") from error
    use_hash_store(default_hash_store())
    return WorkerService(pin)


def catalog(service) -> dict:
    """{"engines": ..., "databases": {root: data}} of the whole runtime (all pages)."""
    engines, databases, damaged, cursor = {}, {}, [], None
    while True:
        page = service.catalog({"limit": 20, **({"cursor": cursor} if cursor else {})})
        engines = page["engines"]
        databases.update(page["databases"])
        damaged += page.get("damaged", [])
        cursor = page.get("next_cursor")
        if cursor is None:
            return {"engines": engines, "databases": databases, "damaged": damaged}


def positive(text: str) -> int:
    """A count of its own: `--threads 0` is no number of threads, and must not read as «as many as you like»."""
    if int(text) < 1:
        raise ValueError
    return int(text)


def read_samples(args) -> tuple[list[tuple[Path, Path | None]], list[str]]:
    """[(R1, R2 or None)] and their labels from -1/-2 or --samples."""
    samples, labels = [], []
    if args.samples:
        if args.reads or args.mates:
            raise Refused("Give either --samples or -1/-2, not both")
        table = linux_path(args.samples)
        try:
            text = table.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            raise Refused(f"{table} is not a UTF-8 text table: save it as UTF-8 text with tabs between its columns") from None
        except OSError as error:
            raise Refused(f"Cannot read the table of samples: {error}") from None
        for number, line in enumerate(text.splitlines(), 1):
            fields = [field.strip() for field in line.split("\t")]
            if not line.strip() or line.startswith("#"):
                continue
            if len(fields) not in (2, 3) or not fields[0] or not fields[1]:
                raise Refused(f"{table}, line {number}: expected `label<TAB>R1[<TAB>R2]`")
            base = table.parent
            first = linux_path(fields[1])
            second = linux_path(fields[2]) if len(fields) == 3 and fields[2] else None
            samples.append((first if first.is_absolute() else base / first,
                            None if second is None else second if second.is_absolute() else base / second))
            labels.append(fields[0])
        if not samples:
            raise Refused(f"{table} names no samples (one per line: `label<TAB>R1[<TAB>R2]`)")
    else:
        if not args.reads:
            raise Refused("Give the reads: -1 FILE [-2 FILE] (repeat for a batch) or --samples TABLE")
        if args.mates and len(args.mates) != len(args.reads):
            raise Refused("Every -1 needs its -2 (or give no -2 at all)")
        from metapool.gui.samples import split_suffix
        for index, first in enumerate(args.reads):
            path = linux_path(first)
            samples.append((path, linux_path(args.mates[index]) if args.mates else None))
            labels.append((split_suffix(path.name) or (path.stem, ""))[0])
    if any((second is None) != (samples[0][1] is None) for _, second in samples):
        raise Refused("All samples of a batch must be single-end, or all paired-end")
    for pair in samples:
        for path in pair:
            if path is not None and not path.is_file():
                raise Refused(f"No such file: {path}")
    seen: set = set()
    for path in (path for pair in samples for path in pair if path is not None):
        if seen & (marks := file_marks(path)):      # its reads would be counted twice, or be their own mates
            raise Refused(f"One file is given twice: {path}")
        seen |= marks
    from metapool.gui.samples import unique_labels
    return samples, unique_labels(labels)


def memory_total_gib() -> float:
    text = Path("/proc/meminfo").read_text()
    return int(text.split("MemTotal:")[1].split()[0]) / 1048576


def find_database(databases: dict, db_id: str) -> tuple[str, dict]:
    for root, data in databases.items():
        if data.get("db_id") == db_id:
            return root, data
    known = ", ".join(sorted(data.get("db_id", "?") for data in databases.values())) or "none"
    raise Refused(f"No database {db_id!r} in this runtime (there are: {known})")


def say(text: str) -> None:
    """Progress goes to stderr: stdout holds only the answer (a line, a table or JSON). A terminal that closed
    meanwhile takes no words, and that is no reason to fail an analysis."""
    try:
        print(time.strftime("%H:%M:%S ") + text, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def command_info(args) -> int:
    service = open_service(args.runtime)
    hello = service.hello()
    listing = catalog(service)
    data = {"metapool": display_version(), "code": str(Path(__file__).resolve().parent),
            "runtime": str(service.root), "runtime_id": hello["runtime_id"],
            "memory_gib": round(memory_total_gib(), 1), "cpu_threads": os.cpu_count(),
            "builds": {"upstream": hello.get("database_builder_build_id"), "greedy": hello.get("greedy_replay_build_id")},
            "engines": sorted(listing["engines"]), "capabilities": hello["capabilities"],
            "databases": sorted(item["db_id"] for item in listing["databases"].values())}
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(f"MetaPool {data['metapool']}, runtime {data['runtime']}")
        print(f"Memory {data['memory_gib']} GiB, {data['cpu_threads']} CPU threads")
        print("Kaiju builds: " + ", ".join(data["engines"]))
        print("Databases: " + (", ".join(data["databases"]) or "none"))
    return 0


def command_databases(args) -> int:
    from metapool.database.methods import methods_of
    listing = catalog(open_service(args.runtime))
    rows = []
    for root, data in sorted(listing["databases"].items(), key=lambda item: item[1]["db_id"]):
        rows.append({"db_id": data["db_id"], "parts": len(data["parts"]), "proteins": data.get("record_count"),
                     "letters": data.get("protein_residues"),
                     "one_part_gib": round(data["part_memory_mb"] / 1024, 1) if "part_memory_mb" in data else None,
                     "all_parts_gib": round(data["all_parts_memory_mb"] / 1024, 1) if "all_parts_memory_mb" in data else None,
                     # the method the database is for (methods.json), as the window shows it
                     "methods": methods_of(data.get("methods"), len(data["parts"])),
                     "protein_format": (data.get("methods") or {}).get("proteins"),
                     "path": root})
    if args.json:
        print(json.dumps({"databases": rows, "damaged": listing["damaged"]}, indent=2, ensure_ascii=False))
        return 0
    print(f"{'database':<32} {'parts':>5} {'proteins':>14} {'letters':>16} {'RAM, one part':>14}  method")
    names = {"whole": "whole index", "parts": "by parts"}
    for row in rows:
        ram = f"{row['one_part_gib']} GiB" if row["one_part_gib"] is not None else "?"
        method = ", ".join(names.get(key, key) for key in row["methods"]) or "none (build it again)"
        print(f"{row['db_id']:<32} {row['parts']:>5} {row['proteins'] or 0:>14,} {row['letters'] or 0:>16,} {ram:>14}  "
              f"{method}")
    for item in listing["damaged"]:
        print(f"damaged, not usable: {item.get('db_id')}: {item.get('error')}")
    return 0


def check_name(args) -> None:
    """--name of the results folder is refused before the analysis, not after it (run;
    resume too, which saves the same folder)."""
    if getattr(args, "name", None) is not None:
        from metapool.results.folder import check_folder_name
        try:
            check_folder_name(args.name)
        except ValueError as error:
            raise Refused(str(error)) from None


def check_method(db_id: str, database: dict, execution: str) -> None:
    """The database must suit the method, as in the window: a database of
    several parts without the proteins of its parts (an early build) is refused here, not
    by a failing job."""
    from metapool.database.methods import PARTS, WHOLE, methods_of
    method = WHOLE if execution == "monolithic" else PARTS
    if method not in methods_of(database.get("methods"), len(database.get("parts", ()))):
        reason = ((database.get("methods") or {}).get("not_for") or {}).get(method)
        raise Refused(f"Database {db_id} is not for the method {method!r}" + (f": {reason}" if reason else ""))


def command_run(args) -> int:
    from metapool.runtime.jobs import MAX_BATCH_SAMPLES, JobSpec
    samples, labels = read_samples(args)
    if len(samples) > MAX_BATCH_SAMPLES:
        raise Refused(f"A batch holds at most {MAX_BATCH_SAMPLES} samples")
    check_name(args)
    out = linux_path(args.out)
    service = open_service(args.runtime)
    controller = service.controller
    hello = service.hello()
    listing = catalog(service)
    root, database = find_database(listing["databases"], args.db)
    pinned = {role: build for role, build in (("upstream", hello.get("database_builder_build_id")),
                                               ("greedy", hello.get("greedy_replay_build_id"))) if build}
    try:
        build, execution = auto_build(listing["engines"], len(database["parts"]), args.mode, pinned)
    except ValueError as error:
        raise Refused(str(error)) from error
    check_method(args.db, database, execution)
    ram_gib = args.ram if args.ram is not None else int(memory_total_gib() * 0.9)
    if ram_gib > memory_total_gib():  # such a limit never trips; Linux would stop Kaiju itself
        say(f"warning: the RAM limit {ram_gib} GiB is above the memory of this Linux "
            f"({memory_total_gib():.0f} GiB); lower --ram or give WSL more memory")
    threads = args.threads or max(1, (os.cpu_count() or 2) - 1)
    try:
        profile = KaijuProfile(mode=args.mode, min_length=args.min_length, min_score=args.min_score,
                               mismatches=args.mismatches, max_evalue=args.evalue, seg_filter=not args.no_seg,
                               threads=threads)
        spec = JobSpec(build, root, samples[0][0], samples[0][1], profile, int(ram_gib * 1024), execution,
                       extra_samples=tuple(samples[1:]), sample_labels=tuple(labels) if len(samples) > 1 else ())
    except (TypeError, ValueError) as error:
        raise Refused(str(error)) from error
    out.mkdir(parents=True, exist_ok=True)  # after every refusal (no empty folder left)
    if not args.quiet:
        say(f"MetaPool {display_version()}: {args.db} ({len(database['parts'])} part(s)), {args.mode.upper()}, "
            f"{len(samples)} sample(s), {threads} threads, RAM limit {ram_gib:g} GiB, build {build}")
    return execute_and_save(args, controller, out, create=spec,
                            describe={"database": args.db, "mode": args.mode, "execution": execution,
                                      "build": build, "samples": len(samples)})


def execute_and_save(args, controller, out: Path, *, create=None, run_id: str | None = None,
                     describe: dict) -> int:
    """Create (or take) a job, execute it with progress on stderr and Ctrl+C as Stop, and
    save its results folder. A stopped job keeps its finished parts: `metapool resume RUN`.
    `kill` and a closed terminal stop it as Ctrl+C does (on_stop_signals: no engine is left running),
    and so does Ctrl+C while the job is still being prepared."""
    from metapool.platform.process import ProcessCancelled, on_stop_signals, restore_signals
    from metapool.runtime.jobs import JobError
    last = [None]

    def progress(event) -> None:
        line = (event.state.value, event.completed_parts, event.total_parts, event.message)
        if line != last[0] and not args.quiet:
            last[0] = line
            say(f"{event.state.value} {event.completed_parts}/{event.total_parts}  {event.message}")
    controller.on_progress = progress
    stopping = threading.Event()  # the job's own from here on: a stop before it runs is not forgotten
    asked: list[int] = []         # the signals so far
    signals = queue.SimpleQueue()

    def stop(signum, frame) -> None:
        if asked:
            raise KeyboardInterrupt
        asked.append(signum)
        signals.put(True)

    def watch() -> None:
        """A signal is handled between two steps of the main thread, which may hold the very locks that stopping
        its engines takes: `kill` could hang the command for good. So a thread stops them."""
        if signals.get():
            stopping.set()
            say("stopping (the job is cancelled; press Ctrl+C again to leave at once)")
            try:
                controller.cancel()
            except Exception:  # the job sees `stopping` and stops what is left, or says why it cannot
                pass

    def check() -> None:
        if asked:
            raise ProcessCancelled("Analysis was cancelled")
    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    previous = on_stop_signals(stop)
    started = time.monotonic()
    try:
        if run_id is None:
            try:
                run_id = controller.create(create, check_cancelled=check)
            except JobError as error:
                raise Refused(str(error)) from error
        if not args.quiet:
            say(f"run {run_id}")
        try:
            if asked:
                stopping.set()
            # execute returns <results>/classification.tsv
            results = Path(controller.execute(run_id, cancel_event=stopping)).parent
        except JobError as error:
            if any(text in str(error) for text in ("Cannot resume", "Cannot execute", "already owned")):
                raise Refused(str(error)) from error
            raise
    except ProcessCancelled:
        say("stopped before the analysis was made; nothing is kept" if run_id is None else
            f"stopped; finished parts are kept: metapool resume {run_id} --out {out}")
        return EXIT_STOPPED
    except (Refused, KeyboardInterrupt):
        raise
    except Exception as error:  # with --quiet nothing has named the run yet
        raise RuntimeError(f"{error}" + ("" if run_id is None else
                           f" (what is finished is kept: metapool resume {run_id} --out {out})")) from error
    finally:
        restore_signals(previous)
        signals.put(False)
        watcher.join(timeout=2)
    if asked and not args.quiet:
        # Ctrl+C after the search was done: the thread above has already said «stopping», and the
        # analysis ended before the controller could see the stop. Say so, or the words would be the
        # last the user reads of a run that in fact finished and is being saved now.
        say("the analysis was already finished when that stop reached it; it is saved as usual")
    try:
        # under the job's lock: a window that runs the same analysis in turns may be deleting a turn it holds a copy of
        with controller.store.acquire(run_id, wait=600):
            saved = save_certified(results, out, args.name or run_id)
    except Refused:
        raise
    except Exception as error:  # hours of search are not lost with a full disk under --out
        raise RuntimeError(f"the analysis is finished, but its folder could not be saved in {out}: {error} "
                           f"(the result is kept: metapool export {run_id} --out FOLDER)") from error
    return report_saved(args, run_id, results, saved, time.monotonic() - started, describe)


def save_certified(results: Path, out: Path, name: str) -> Path:
    """The results folder saved from the files its completion certificate lists, each copy compared with its SHA-256 there.
    The caller holds the job's lock."""
    from metapool.platform.unfinished import claims_of, sweep
    from metapool.results.folder import save_results_folder
    from metapool.runtime.wsl_worker import RELEASE_RECORD, RELEASED_MESSAGE
    if (results.parent / RELEASE_RECORD).exists():
        raise Refused(RELEASED_MESSAGE)
    certificate = (results / "completion.json").read_bytes()
    certified = {file: pin["sha256"] for file, pin in json.loads(certificate)["files"].items()}
    certified["completion.json"] = hashlib.sha256(certificate).hexdigest()  # it does not list itself
    out.mkdir(parents=True, exist_ok=True)
    claims = claims_of(results.parents[2])      # the runtime's: <root>/runs/<job>/results
    sweep(claims)                               # a command killed as it saved left its copy half-made
    return save_results_folder(results, out, name, certified=certified, claims=claims)


def report_saved(args, run_id: str, results: Path, saved: Path, seconds: float, describe: dict) -> int:
    """The answer line (or JSON) after a results folder was saved: run, resume, export."""
    summary = json.loads((results / "summary.json").read_text(encoding="utf-8")) if (results / "summary.json").is_file() else {}
    report = {"run_id": run_id, **describe, "objects": summary.get("objects"), "classified": summary.get("classified"),
              "seconds": round(seconds, 1), "results": str(saved)}
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(f"done in {report['seconds']} s: {report['objects']} reads/pairs, {report['classified']} classified. "
              f"Results: {saved}")
    return 0


def describe_job(spec: dict, **extra) -> dict:
    """What `resume` and `export` report about a job they did not create."""
    return {"database": Path(spec.get("database_root", "")).name, "mode": spec.get("profile", {}).get("mode"),
            "execution": spec.get("mode"), "build": spec.get("engine_build_id"),
            "samples": 1 + len(spec.get("extra_samples", ())), **extra}


def command_resume(args) -> int:
    """Continue a stopped or failed analysis; finished parts are not searched again."""
    check_name(args)
    service = open_service(args.runtime)
    controller = service.controller
    try:
        state = controller.load(args.run_id)
    except Exception as error:
        raise Refused(f"No analysis {args.run_id!r} in this runtime ({error})") from error
    # A job still executing elsewhere (the window, another command line) holds its OS lock:
    # execute() then refuses ("already owned by a running worker"). A "running" state left by
    # a crash or a closed window is resumed.
    spec = state.get("spec", {})
    out = linux_path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    if not args.quiet:
        say(f"MetaPool {display_version()}: resuming {args.run_id} ({state.get('state')}, "
            f"parts {state.get('completed_parts')}/{state.get('total_parts')})")
    return execute_and_save(args, controller, out, run_id=args.run_id, describe=describe_job(spec, resumed=True))


def command_export(args) -> int:
    """Save the results folder of a finished analysis again:
    the folder `run --out` writes, made from the result kept in the runtime once it matches its
    completion certificate (every file's place, size and SHA-256). Export never searches: an
    analysis that did not finish is refused (`resume` continues it), and so is one whose
    certificate is missing or whose files changed. The database and the reads are not needed."""
    from metapool.runtime.jobs import JobError
    check_name(args)
    controller = open_service(args.runtime).controller
    try:
        state = controller.load(args.run_id)
    except Exception as error:
        raise Refused(f"No analysis {args.run_id!r} in this runtime ({error})") from error
    if state.get("state") != "completed":
        raise Refused(f"Analysis {args.run_id} is {state.get('state')}, not completed: only a finished result is "
                      f"exported (continue it with `metapool resume {args.run_id} --out FOLDER`)")
    started = time.monotonic()
    out = linux_path(args.out)
    created = not out.exists()
    try:
        # Under the job's lock nobody executes it meanwhile, and an export itself never searches. The copy is
        # made under the same lock, of the certificate's files only, each compared with its SHA-256 there: a
        # file added to the result, or changed after the check, does not go along.
        with controller.store.acquire(args.run_id):
            classification = controller._completed_result(args.run_id)
            if classification is None:
                raise Refused(f"Analysis {args.run_id} has no completion certificate: its result cannot be checked")
            results = Path(classification).parent
            saved = save_certified(results, out, args.name or args.run_id)
    except (JobError, ValueError, KeyError) as error:
        if created and out.is_dir() and not any(out.iterdir()):
            out.rmdir()  # a refusal leaves no empty folder, as for `run`
        raise Refused(f"{args.run_id}: {error}") from error
    except Refused:
        if created and out.is_dir() and not any(out.iterdir()):
            out.rmdir()
        raise
    return report_saved(args, args.run_id, results, saved, time.monotonic() - started,
                        describe_job(state.get("spec", {}), exported=True))


def command_runs(args) -> int:
    service = open_service(args.runtime)
    rows = []
    for run in service.controller.list_runs()[:args.last]:
        spec = run.get("spec", {})
        rows.append({"run_id": run.get("run_id"), "state": run.get("state"),
                     "database": Path(spec.get("database_root", "")).name, "mode": spec.get("mode"),
                     "search": spec.get("profile", {}).get("mode"), "parts": f"{run.get('completed_parts')}/{run.get('total_parts')}"})
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
    else:
        for row in rows:
            print(f"{row['run_id']}  {row['state']:<10} {row['database']:<28} {row['search'] or '':<6} {row['mode'] or '':<14} {row['parts']}")
    return 0


def finished_result(service, run_id: str, sample: int | None):
    """(run folder, database pin, kaiju/ folder) of a completed analysis, checked
    against its completion certificate. The reads of the analysis are not needed
    (they may have been moved since): only the result and its database."""
    from metapool.engines.kaiju.registry import contained_path, sha256_file
    from metapool.results.ranks import SUMMARY_RANKS
    controller = service.controller
    try:
        state = controller.load(run_id)
    except Exception as error:
        raise Refused(f"No analysis {run_id!r} in this runtime ({error})") from error
    if state.get("state") != "completed":
        raise Refused(f"Analysis {run_id} is {state.get('state')}, not completed")
    run, _ = controller.store.paths(run_id)
    results = run / "results"
    manifest = state["manifest"]
    try:
        certificate = json.loads((results / "completion.json").read_text(encoding="utf-8"))
        if certificate.get("manifest_sha256") != sha256_file(run / "manifest.json"):
            raise ValueError("the completion certificate belongs to another job manifest")
        ours = results / "samples" / f"{sample:02d}" / "kaiju" if sample else results / "kaiju"
        if not (ours / "kaiju.out").is_file():
            raise Refused("This result has no Kaiju files" + (" for that sample" if sample else
                                                               "; for a batch give --sample N"))
        prefix = ours.relative_to(results).as_posix() + "/"
        files = certificate.get("files", {})
        # Every file of our side that the comparison reads is pinned by the certificate: a count of
        # the pinned files under kaiju/ would not say that these are among them.
        for name in [prefix + "kaiju.out"] + [prefix + f"summary_{rank}.tsv" for rank in SUMMARY_RANKS]:
            if name not in files:
                raise ValueError("the completion certificate does not pin " + name)
        for name, pin in files.items():
            if name.startswith(prefix) and sha256_file(contained_path(results, name)) != pin["sha256"]:
                raise ValueError(f"{name} changed since the analysis finished")
        database = controller.finished_database(manifest)
    except Refused:
        raise
    except Exception as error:
        raise Refused(f"{run_id}: {error}") from error
    return run, database, ours


def command_compare(args) -> int:
    from metapool.engines.kaiju.registry import sha256_file
    from metapool.results.compare_kaiju import CompareError, compare_with_other, comparison_folder
    from metapool.results.ranks import SUMMARY_RANKS
    service = open_service(args.runtime)
    controller = service.controller
    postprocess = controller.postprocess
    if postprocess is None:
        raise Refused("This runtime has no Kaiju helper tools for a comparison")
    other = linux_path(args.kaiju_out)
    if not other.is_file():
        raise Refused(f"No such file: {other}")
    run, database, ours = finished_result(service, args.run, args.sample)
    digest = sha256_file(other)

    def run_tool(argv) -> None:
        done = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=6 * 3600,
                              env={"PATH": "/usr/bin:/bin", "LC_ALL": "C", "LANG": "C"})
        if done.returncode:
            raise CompareError(f"kaiju2table failed ({done.returncode}): {done.stderr[-300:]}")
    postprocess.verify()
    try:
        # The sample is part of the name: comparing another sample of a batch with the same file must not
        # take the place of this one's comparison.
        with comparison_folder(run, "cli-" + digest[:32] + (f"-s{args.sample:02d}" if args.sample else "")) as work:
            report = compare_with_other(ours_kaiju=ours, other=other, work=work, nodes=database.taxonomy,
                                        names=database.names, kaiju2table=postprocess.helpers.root / "bin" / "kaiju2table",
                                        ranks=SUMMARY_RANKS, run_tool=run_tool)
            report.update(run_id=args.run, sample=args.sample, other={"path": str(other), "sha256": digest})
            (work / "comparison.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    except CompareError as error:
        raise Refused(str(error)) from error
    if args.save:
        target = linux_path(args.save)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            # Never over a file that is there: `--save` is given a name by hand, and the comparison's
            # own files (kaiju.out, classification.tsv) are what a slip of the hand would name.
            with target.open("x", encoding="utf-8") as stream:
                stream.write(json.dumps(report, indent=2) + "\n")
        except FileExistsError:
            raise Refused(f"{target} is there already: give --save a name of its own, or delete that file") from None
    reads = report["reads"]
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(f"reads: MetaPool {reads['reads_metapool']:,} (classified {reads['classified_metapool']:,}), "
              f"other {reads['reads_other']:,} (classified {reads['classified_other']:,})")
        print(f"differences: status {reads['status_differences']}, taxon {reads['taxid_differences']}, "
              f"length/score {reads['length_differences'] if reads['length_compared'] else 'not compared'}, "
              f"only in MetaPool {reads['only_in_metapool']}, only in the other {reads['only_in_other']}")
        for rank, table in report["ranks"].items():
            print(f"rank table {rank}: {'equal' if table['equal'] else 'DIFFERENT'}")
        print("EQUAL" if report["equal"] else "DIFFERENT")
    return 0 if report["equal"] else EXIT_DIFFERENT


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(prog="metapool", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--version", action="version", version="MetaPool " + display_version())
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--runtime", type=linux_path, help="MetaPool runtime folder (default: $METAPOOL_RUNTIME, "
                                                         "else the newest ~/metapool-wsl-runtime-v*)")
    common.add_argument("--json", action="store_true", help="print the answer as JSON")
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("info", parents=[common], help="the runtime, its builds and memory").set_defaults(handler=command_info)
    commands.add_parser("databases", parents=[common], help="databases of the runtime").set_defaults(handler=command_databases)
    run = commands.add_parser("run", parents=[common], help="run an analysis and save its results folder")
    run.add_argument("--db", required=True, help="database ID (see `metapool databases`)")
    run.add_argument("--mode", choices=("mem", "greedy"), default="mem", help="Kaiju search (default mem)")
    run.add_argument("-1", "--reads", action="append", help="reads (FASTA/FASTQ, also .gz); repeat for a batch")
    run.add_argument("-2", "--mates", action="append", help="second reads of the pairs, in the order of -1")
    run.add_argument("--samples", help="table of a batch: label<TAB>R1[<TAB>R2] per line (paths relative to the table)")
    run.add_argument("--out", required=True, help="folder that receives MetaPool_<name>/ with the results")
    run.add_argument("--name", help="name of the results folder (default: the run ID)")
    run.add_argument("--threads", type=positive, help="CPU threads (default: all but one)")
    run.add_argument("--ram", type=float, help="RAM limit of Kaiju in GiB (default: 90 %% of the memory)")
    run.add_argument("--min-length", type=int, default=11, help="minimum match length in amino acids (default 11)")
    run.add_argument("--min-score", type=int, default=65, help="Greedy: minimum score (default 65)")
    run.add_argument("--mismatches", type=int, default=3, help="Greedy: mismatches allowed (default 3)")
    run.add_argument("--evalue", type=float, default=0.01, help="Greedy: maximum E-value (default 0.01)")
    run.add_argument("--no-seg", action="store_true", help="switch the SEG low-complexity filter off")
    run.add_argument("--quiet", action="store_true", help="print only the final line")
    run.set_defaults(handler=command_run)
    resume = commands.add_parser("resume", parents=[common], help="continue a stopped analysis")
    resume.add_argument("run_id", metavar="RUN", help="run ID (see `metapool runs`)")
    resume.add_argument("--out", required=True, help="folder that receives MetaPool_<name>/ with the results")
    resume.add_argument("--name", help="name of the results folder (default: the run ID)")
    resume.add_argument("--quiet", action="store_true", help="print only the final line")
    resume.set_defaults(handler=command_resume)
    export = commands.add_parser("export", parents=[common],
                                 help="save the results folder of a finished analysis again (nothing is searched)")
    export.add_argument("run_id", metavar="RUN", help="run ID (see `metapool runs`)")
    export.add_argument("--out", required=True, help="folder that receives MetaPool_<name>/ with the results")
    export.add_argument("--name", help="name of the results folder (default: the run ID)")
    export.set_defaults(handler=command_export)
    runs = commands.add_parser("runs", parents=[common], help="analyses of the runtime")
    runs.add_argument("--last", type=int, default=20, help="how many (default 20)")
    runs.set_defaults(handler=command_runs)
    commands.add_parser("trim", help="cut the adapters and poor ends off reads (metapool trim --help)")
    compare = commands.add_parser("compare", parents=[common], help="a finished analysis against another Kaiju output")
    compare.add_argument("--run", required=True, help="run ID (see `metapool runs`)")
    compare.add_argument("--kaiju-out", required=True, help="the other Kaiju output (kaiju.out, also .gz)")
    compare.add_argument("--sample", type=int, help="sample number of a batch")
    compare.add_argument("--save", help="write the comparison as JSON to this file")
    compare.set_defaults(handler=command_compare)
    return cli


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["trim"]:        # a program of its own, which the window starts as well
        from metapool.trim import cli as trim
        return trim.main(argv[1:])
    args = parser().parse_args(argv)
    if not sys.platform.startswith("linux"):
        print("metapool: this command runs inside the MetaPool Linux system; on Windows use tools\\MetaPool-cli.cmd",
              file=sys.stderr)
        return EXIT_REFUSED
    from metapool.platform.process import more_open_files
    more_open_files()
    try:
        return args.handler(args)
    except Refused as error:
        print(f"metapool: {error}", file=sys.stderr)
        return EXIT_REFUSED
    except KeyboardInterrupt:
        print("metapool: stopped", file=sys.stderr)
        return EXIT_STOPPED
    except Exception as error:  # a failed job: the reason, not a traceback (METAPOOL_DEBUG=1 shows it)
        if os.environ.get("METAPOOL_DEBUG") == "1":
            raise
        print(f"metapool: failed: {error}", file=sys.stderr)
        return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
