"""Trimming on the command line, inside the MetaPool Linux system: `metapool trim …`.

  metapool trim -1 S1_R1.fastq.gz -2 S1_R2.fastq.gz --out trimmed
  metapool trim --samples table.tsv --out trimmed [--adapters nextera] [--tail-quality 20] [--shortest 33]

Cuts the adapters and the poor ends off the reads of every sample with fastp, for MetaPool and MetaCleaner: shotgun reads
of Illumina and MGI. (Not for amplicons: MetaGenus cuts their primers itself.) The samples' own files are only read. --out is a
new folder; it gets <label>_R1.trimmed.fq.gz and _R2, fastp's own numbers of every sample (<label>.fastp.json),
trimming.json (the settings, the commands, every read counted, SHA-256 of what went in and came out) and trimming.html, a page
to look at. A sample's files appear when it is whole; a stop keeps the samples that are done.

Paths may be Windows paths (C:\\folder\\file). --json-progress prints one JSON line per event (for the window).
Exit status: 0 done, 1 failed, 2 refused or stopped by the window, 130 stopped (Ctrl+C, `kill`, a closed terminal).
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from contextlib import ExitStack
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sys
import threading
import time
import uuid

from metapool import __version__, display_version
from metapool.cli import Refused, default_runtime, linux_path, positive, read_samples
from metapool.core.files import rename_new
from metapool.core.words import Text
from metapool.platform.process import ProcessCancelled, ProcessRunner, interrupt, on_stop_signals, restore_signals
from metapool.platform.unfinished import claimed, claims_of, sweep
from metapool.trim import report
from metapool.trim.provenance import CLEANED_BEFORE, RECORD, seem_cleaned
from metapool.trim.reads import TrimError
from metapool.trim.trim import KINDS, Sample, Settings, checked, marks, packed, trim_sample

FASTP_BUILD = "fastp-1.4.0-linux-ubuntu24-v1"
TOOLS = Path(".local/share/metapool/tools/fastp")   # in the home folder
PAGE = "trimming.html"
HELD = 60               # seconds to wait for a program that holds a new file
LOOKING = 8             # files looked at at once
EXIT_FAILED, EXIT_REFUSED, EXIT_STOPPED = 1, 2, 130
STOP = threading.Event()


def fastp_package(root: Path | None = None) -> tuple[Path, dict]:
    from metapool.engines.kaiju.registry import sha256_file
    from metapool.results.kaiju_outputs import PinnedPackage
    root = root or Path.home() / TOOLS / FASTP_BUILD
    if not (root / "tools.json").is_file():
        raise TrimError("The package of {program} is not installed: {folder}. It comes with the Linux packages of this version",
                        program="fastp", folder=str(root))
    digest = sha256_file(root / "tools.json")
    manifest = PinnedPackage(root, "tools.json", digest, "fastp-tools").verify()
    return root / "bin/fastp", {"build_id": manifest["build_id"], "version": manifest["version"], "tools_json_sha256": digest}


def claims_folder(args) -> Path | None:
    """Where the folder in the making is noted (platform/unfinished.py): in the runtime; without one nowhere."""
    try:
        return claims_of(linux_path(args.runtime) if args.runtime else default_runtime())
    except (Refused, OSError):
        return None


def watch_stdin() -> None:
    """--stop-on-eof: the window closes our stdin to stop (cleaner/cli.py says why the descriptor itself is read)."""
    try:
        while os.read(0, 4096):
            pass
    except OSError:
        pass
    STOP.set()


def check_stop() -> None:
    if STOP.is_set():
        raise ProcessCancelled("stopped")


def emit(args, event: str, text: Text | None = None, **values) -> None:
    if args.json_progress:
        print(json.dumps({"event": event, **({"text": text.shown(args.language)} if text else {}), **values}, ensure_ascii=False), flush=True)
    elif text:
        print(text.shown(args.language), flush=True)


def taken(args) -> list[Sample]:
    """The samples; the names of their new files differ whatever their labels are (Windows takes «Bee» and «bee» for one)."""
    from metapool.cleaner.cli import file_label, pair_label
    from metapool.gui.samples import numbered, unique_labels
    pairs, labels = read_samples(args)
    if not args.samples:        # a table names its samples itself
        labels = unique_labels([pair_label(label, first, second) if second else label for label, (first, second) in zip(labels, pairs)])
    names = numbered([file_label(label) for label in labels], str.casefold)
    return [Sample(label, name, first, second) for label, name, (first, second) in zip(labels, names, pairs)]


def room(samples: list[Sample]) -> int:
    """Bytes the new files may take: an archive about what it was, plain text a third of it."""
    return sum(int(path.stat().st_size * (1.15 if packed(path) else 0.4)) for sample in samples for path in sample.files) + (len(samples) << 20)


def moved(source: Path, target: Path, named: Callable[[Path, Path], object] = rename_new) -> None:
    """The file gets its name. Windows does not rename a file that another program holds (OneDrive, an antivirus look into new ones)."""
    until = time.monotonic() + HELD
    while True:
        try:
            return named(source, target)
        except PermissionError:
            if time.monotonic() > until:
                raise TrimError("Another program has {file} open, and it could not get its name. Close it and begin again", file=source.name) from None
        time.sleep(0.5)


def written(path: Path, text: str) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())


def command_trim(args) -> int:
    letters = args.adapters if args.adapters in {"auto", "none", *KINDS} else args.adapters.upper()
    settings = Settings(letters, args.tail_quality, args.shortest, args.poly_g)
    samples, out = taken(args), linux_path(args.out)
    if out.exists():
        raise TrimError("{folder} is there already: give a new folder", folder=str(out))
    program, package = fastp_package()
    cleaned = seem_cleaned(sample.first for sample in samples)
    if cleaned:
        emit(args, "advice", Text(CLEANED_BEFORE, count=cleaned))
    out.parent.mkdir(parents=True, exist_ok=True)
    need, free = room(samples), shutil.disk_usage(out.parent).free
    if need > free:
        raise TrimError("The new files need about {need} GiB, and the disk of the new folder has {free} GiB free", need=(need / (1 << 30), 1), free=(free / (1 << 30), 1))
    record = {"schema_version": 1, "program": "MetaPool", "kind": "trimming", "version": display_version(), "version_pep440": __version__,
              "started_utc": datetime.now(timezone.utc).isoformat(), "fastp": package,
              "settings": {"adapters": settings.adapters, "tail_quality": settings.tail_quality, "shortest": settings.shortest, "poly_g": settings.poly_g},
              "threads": args.threads, "asked": len(samples), "samples": []}
    with ExitStack() as held:
        staging = held.enter_context(claimed(claims_folder(args), out.parent / f".{out.name}.trimming-{uuid.uuid4().hex[:12]}"))
        staging.mkdir()
        held.callback(shutil.rmtree, staging, ignore_errors=True)
        try:
            _every_sample(args, samples, settings, program, staging, out, record)
        except BaseException:
            if record["samples"]:           # those that are done stay, and the window says how many
                args.done = (len(record["samples"]), len(samples), str(out))
            raise
    left = sum(sample["records"] - sample["kept"] for sample in record["samples"])
    emit(args, "done", Text("Trimmed samples: {number}. Their new files, trimming.json and trimming.html: {folder}", number=len(samples), folder=str(out)),
         folder=str(out), left_out=left, samples=[{key: sample[key] for key in ("label", "records", "kept", "outputs", "paired")} for sample in record["samples"]])
    return 0


def _every_sample(args, samples: list[Sample], settings: Settings, program: Path, staging: Path, out: Path, record: dict) -> None:
    from metapool.runtime import helpers
    files = [path for sample in samples for path in sample.files]
    count = helpers.how_many(len(files), args.threads, most=min(LOOKING, len(files)), worth=1)
    pool = helpers.start(count, helpers.Setup("metapool.trim.reads", "helper"), reads_work(), folder=staging, log=staging / "helpers.log", check=check_stop)
    runner = ProcessRunner(cancel_event=STOP)
    drawn = []
    try:
        # every file is looked at first: what is no FASTQ is told now, not after an hour of the others
        asked = [[pool.submit("look", str(path), marks()) for path in sample.files] for sample in samples]
        pool.wait()
        seen = [[one.result() for one in some] for some in asked]
        for sample, looks in zip(samples, seen):
            checked(sample, looks)
        for number, (sample, looks) in enumerate(zip(samples, seen), 1):
            check_stop()
            args.begun = True
            emit(args, "sample", Text("[{number}/{total}] {sample}: trimming…", number=number, total=len(samples), sample=sample.label),
                 number=number, total=len(samples), label=sample.label)
            entry = trim_sample(runner, program, pool, sample, looks, staging, settings, args.threads)
            # the record of it is whole too before a file gets its name: a full disk is met here
            whole = record | {"samples": [*record["samples"], entry], "finished_utc": datetime.now(timezone.utc).isoformat()}
            drawn.append(report.curves(json.loads((staging / entry["fastp_json"]).read_text(encoding="utf-8"))))
            written(staging / PAGE, report.page(whole, drawn, args.language))
            written(staging / RECORD, json.dumps(whole, indent=2, ensure_ascii=False) + "\n")
            check_stop()
            if number == 1:
                try:
                    out.mkdir()
                except FileExistsError:
                    raise TrimError("{folder} is there already: give a new folder", folder=str(out)) from None
            for name in [*sample.outputs, entry["fastp_json"]]:
                moved(staging / name, out / name)
            for name in (PAGE, RECORD):
                moved(staging / name, out / name, os.replace)
            record.update(whole)
            emit(args, "sample_done", Text("[{number}/{total}] {sample}: {records} {what}, kept {kept}", number=number, total=len(samples),
                                           sample=sample.label, records=entry["records"], what=Text("pairs") if entry["paired"] else Text("reads"),
                                           kept=entry["kept"]),
                 number=number, total=len(samples), label=sample.label, records=entry["records"], kept=entry["kept"], paired=entry["paired"],
                 adapters=entry["adapters"], left_out=entry["left_out"])
        pool.close()
    except BaseException:
        pool.abort()
        raise


def reads_work():
    from metapool.trim import reads
    return reads.work


def parser(prog: str = "metapool trim") -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(prog=prog, description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--runtime", help="MetaPool runtime folder (default: $METAPOOL_RUNTIME, else the newest)")
    cli.add_argument("--json-progress", action="store_true", help="one JSON line per event")
    cli.add_argument("--stop-on-eof", action="store_true", help="stop when standard input closes (the window)")
    cli.add_argument("--language", default="en", help="language of the messages and of trimming.html (en, ru, …)")
    cli.add_argument("-1", dest="reads", action="append", default=[], help="reads (R1), FASTQ, also .gz; repeat for more samples")
    cli.add_argument("-2", dest="mates", action="append", default=[], help="mates (R2), one per -1")
    cli.add_argument("--samples", help="table: label<TAB>R1[<TAB>R2]")
    cli.add_argument("--out", required=True, help="a new folder for the trimmed files")
    cli.add_argument("--adapters", default="auto", help="auto: the known ones are looked for in the reads (default); " + ", ".join(
        f"{key}: {kind.name}" for key, kind in KINDS.items()) + "; none: not cut; or letters, those of R1 and R2 with a comma between")
    cli.add_argument("--tail-quality", type=int, default=20, help="tails are cut where the mean of 4 letters is lower (default 20; 0: not cut)")
    cli.add_argument("--shortest", type=int, default=33, help="shorter reads are left out (default 33: 11 amino acids)")
    cli.add_argument("--poly-g", choices=("auto", "yes", "no"), default="auto", help="cut runs of G off the ends (default auto: if the reads have them)")
    cli.add_argument("--threads", type=positive, default=max(1, (os.cpu_count() or 2) - 1))
    return cli


def main(argv=None, prog: str = "metapool trim") -> int:
    from metapool.gui.i18n import LANGUAGES, translate_runtime
    args = parser(prog).parse_args(argv)
    args.done, args.begun = None, False
    if args.language not in LANGUAGES:
        args.language = "en"
    if not sys.platform.startswith("linux"):
        print(f"{prog}: this command runs inside the MetaPool Linux system", file=sys.stderr)
        return EXIT_REFUSED
    if args.stop_on_eof:
        threading.Thread(target=watch_stdin, daemon=True).start()
    signalled: list[int] = []

    def stop(signum, frame) -> None:
        """Ctrl+C, `kill` and a closed terminal stop the work as the window does; once more: at once."""
        if signalled:
            interrupt(signum, frame)
        signalled.append(signum)
        STOP.set()
    previous = on_stop_signals(stop)
    try:
        sweep(claims_folder(args))      # what a killed one left half-made
        return command_trim(args)
    except (KeyboardInterrupt, ProcessCancelled):
        message, code = Text("Stopped as requested; nothing unfinished was published").shown(args.language), EXIT_REFUSED
    except TrimError as error:
        message, code = error.shown(args.language), EXIT_FAILED if args.begun else EXIT_REFUSED
    except (Refused, ValueError, RuntimeError) as error:
        message, code = translate_runtime(str(error), args.language), EXIT_FAILED if args.begun else EXIT_REFUSED
    except Exception as error:          # a full disk, a file that went away: the reason, not a traceback
        if os.environ.get("METAPOOL_DEBUG") == "1":
            raise
        message = translate_runtime(str(error) if isinstance(error, OSError) else f"{type(error).__name__}: {error}", args.language)
        code = EXIT_FAILED
    finally:
        restore_signals(previous)
    if signalled:       # Ctrl+C reaches fastp as well, and its end is not the reason
        message, code = Text("Stopped as requested; nothing unfinished was published").shown(args.language), EXIT_STOPPED
    kept = {}
    if args.done:
        done, asked, folder = args.done
        kept = {"done": done, "asked": asked, "folder": folder}
    if args.json_progress:          # the window says itself what is done: it knows the folder by its Windows name
        print(json.dumps({"event": "refused", "message": message, **kept}, ensure_ascii=False), flush=True)
    if kept:
        message += "\n" + Text("Done before that: {done} of {asked} samples, in {folder}", **kept).shown(args.language)
    print(f"{prog}: {message}", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
