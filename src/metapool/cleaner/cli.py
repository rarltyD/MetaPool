"""MetaCleaner on the command line, inside the MetaPool Linux system.

  metacleaner info
  metacleaner hosts
  metacleaner summarize GENOME.fna[.gz]
  metacleaner host-build --fasta GENOME.fna.gz --id apis_mellifera_HAv3.1 \
      --organism "Apis mellifera" --accession GCF_003254395.2 [--keep-unplaced] [--extra phix.fna]
  metacleaner clean --host apis_mellifera_HAv3.1 -1 R1.fq.gz -2 R2.fq.gz --out cleaned [--keep-host]

Windows paths (C:\\dir\\file) work. Host databases live in <runtime>/hosts; Bowtie2 is
the pinned package in ~/.local/share/metapool/tools/bowtie2. «clean» writes into a
new folder: the cleaned files of every sample and cleaning.json (counts, SHA-256 of
every input and output, the host database and the Bowtie2 command); the folder
appears only when every sample is done. With --per-sample (what the window asks for) --out
is the results folder and every sample gets its own folder <label>_<date-time> with
its own cleaning.json, published as soon as that sample is done. --json-progress prints one JSON line per
event (for the MetaCleaner window).
Exit status: 0 done, 1 failed, 2 refused or stopped by the window, 130 stopped (Ctrl+C,
`kill`, a closed terminal).
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable
from contextlib import ExitStack
from datetime import datetime, timezone
from itertools import chain, count
import json
import os
from pathlib import Path
import shutil
import sys
import threading
import time
import uuid

from metapool import __version__, display_version
from metapool.cleaner import NAME, clean, host
from metapool.cli import Refused, default_runtime, linux_path, positive, read_samples
from metapool.core.files import rename_new
from metapool.platform.process import interrupt, on_stop_signals, restore_signals
from metapool.platform.unfinished import claimed, claims_of, sweep
from metapool.trim.provenance import find_trimming

BOWTIE2_BUILD = "bowtie2-2.5.5-linux-ubuntu24-v1"
TOOLS = Path.home() / ".local/share/metapool/tools/bowtie2"
HELD = 60           # seconds to wait for a program that holds a file of a finished cleaning


class Held(clean.CleaningError):
    """The cleaned reads are whole, but another program keeps their folder from getting its name."""


def bowtie2_package(root: Path | None = None) -> tuple[Path, dict]:
    from metapool.engines.kaiju.registry import sha256_file
    from metapool.results.kaiju_outputs import PinnedPackage
    root = root or TOOLS / BOWTIE2_BUILD
    if not (root / "tools.json").is_file():
        raise Refused(f"Bowtie2 package not found: {root} (install this MetaCleaner version's Linux packages)")
    digest = sha256_file(root / "tools.json")
    PinnedPackage(root, "tools.json", digest, "bowtie2-tools").verify()
    manifest = json.loads((root / "tools.json").read_text(encoding="utf-8"))
    return root, {"build_id": manifest["build_id"], "version": manifest["version"], "tools_json_sha256": digest,
                  "align_sha256": manifest["files"]["libexec/bowtie2-align-s"]}


def hosts_folder(args) -> Path:
    """--hosts, else <runtime>/hosts; the runtime as for `metapool` (--runtime, METAPOOL_RUNTIME, the newest)."""
    return linux_path(args.hosts) if args.hosts else (linux_path(args.runtime) if args.runtime
                                                       else default_runtime()) / "hosts"


def claims_folder(args) -> Path | None:
    """Where folders in the making are noted (platform/unfinished.py): in the runtime; without one nowhere."""
    try:
        return claims_of(linux_path(args.runtime) if args.runtime else default_runtime())
    except (Refused, OSError):
        return None


def available_mb() -> int:
    text = Path("/proc/meminfo").read_text()
    return int(text.split("MemAvailable:")[1].split()[0]) // 1024


STOP = threading.Event()
STOPPED = "Stopped as requested; nothing unfinished was published"
EXIT_FAILED, EXIT_REFUSED, EXIT_STOPPED = 1, 2, 130


def watch_stdin() -> None:
    """--stop-on-eof: the window closes our stdin to stop (wsl.exe may not pass a kill on).

    It reads the descriptor itself, not sys.stdin.buffer: a daemon thread waiting inside the
    buffered reader holds its lock, and Python then aborted at exit (code 134) after a finished
    host build or cleaning, so the window said «Not done»."""
    try:
        while os.read(0, 4096):
            pass
    except OSError:
        pass
    STOP.set()


def check_stop() -> None:
    if STOP.is_set():
        raise clean.CleaningError(STOPPED)


def emit(args, event: str, **fields) -> None:
    if args.json_progress:
        print(json.dumps({"event": event, **fields}, ensure_ascii=False), flush=True)
    elif "text" in fields:
        print(fields["text"], flush=True)


def command_info(args) -> int:
    root, package = bowtie2_package()
    print(json.dumps({"program": NAME, "version": display_version(), "hosts": str(hosts_folder(args)),
                      "bowtie2": package | {"path": str(root)}}, indent=2, ensure_ascii=False))
    return 0


def command_hosts(args) -> int:
    found = host.list_hosts(hosts_folder(args))
    if args.json:
        print(json.dumps(found, ensure_ascii=False))
    elif not found:
        print("No host databases yet: metacleaner host-build --fasta GENOME --id ID --organism NAME --accession ACC")
    for item in [] if args.json else found:
        print(f"{item['id']}\t{item['organism']}\t{item['accession']}\t{item['letters']:,} letters\t{item['kept']}")
    return 0


def command_summarize(args) -> int:
    summary = host.summarize(linux_path(args.fasta), check_stop)
    keep, warnings = host.selection(summary, args.keep_unplaced)
    data = {key: summary[key] for key in ("file", "sequences", "letters", "kinds", "has_chromosomes",
                                           "has_mitochondrion")}
    data.update(kept_sequences=len(keep), kept_letters=sum(i.length for i in summary["items"] if i.name in keep),
                warnings=warnings, index_memory_mb=host.index_memory_mb(
                    sum(i.length for i in summary["items"] if i.name in keep)))
    print(json.dumps(data, ensure_ascii=False, indent=None if args.json else 2))
    return 0


def command_host_build(args) -> int:
    root, package = bowtie2_package()
    target = host.build_host(linux_path(args.fasta), hosts_folder(args), args.id, organism=args.organism,
                             accession=args.accession, bowtie2_build=[str(root / "bin/bowtie2-build-s")],
                             bowtie2_package=package, keep_unplaced=args.keep_unplaced,
                             extras=[linux_path(extra) for extra in args.extra], phix=not args.no_phix,
                             threads=args.threads,
                             available_mb=available_mb(), check=check_stop, claims=claims_folder(args))
    manifest = host.load_host(target)
    emit(args, "done", host=args.id, path=str(target), warnings=manifest["warnings"],
         text=f"Host database {args.id}: {manifest['selected']['sequences']} sequences, "
              f"{manifest['selected']['letters']:,} letters ({manifest['kept']}) -> {target}" +
              "".join(f"\nWarning: {warning}" for warning in manifest["warnings"]))
    return 0


def file_label(label: str) -> str:
    """The label as part of one file name on Linux and Windows: a label of a
    --samples table may hold / \\ : * ? " < > | or control characters, which made a cleaning
    fail with a traceback. Other labels (spaces, (2), letters of any script) stay as they are, but for the end of a very
    long one: Linux gives the name of a file 255 bytes, and what follows the label needs some. And for a name of
    Windows' own devices: to Windows 10 «con.fq.gz» is the console, neither read nor deleted. cleaning.json keeps the
    label itself."""
    import re
    safe = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', "_", label).strip(" .")
    safe = re.sub(r"(?i)^(con|prn|aux|nul|com[0-9]|lpt[0-9])(?= *(\.|$))", r"\1_", safe)
    while len(os.fsencode(safe)) > 200:
        safe = safe[:-1].rstrip(" .")
    return safe or "sample"


def output_name(label: str, role: str, source: Path, kind: str) -> str:
    from metapool.runtime.input import _open
    with _open(source, "rb") as stream:
        first = stream.read(4096).lstrip()
    extension = "fa" if first.startswith(b">") else "fq"
    label = file_label(label)
    return f"{label}_{role}.{kind}.{extension}.gz" if role else f"{label}.{kind}.{extension}.gz"


def pair_label(label: str, first: Path, second: Path) -> str:
    """S1 for S1_R1.fq.gz + S1_R2.fq.gz: the files' common name without the mate mark, as «From folder…» of the windows gives it."""
    import re
    from metapool.gui.samples import pair_by_common_name, split_suffix
    if found := pair_by_common_name([first, second])[2]:
        return found[0]
    bases = [(split_suffix(path.name) or (path.stem, ""))[0] for path in (first, second)]
    for one, two in (("_R1", "_R2"), ("_r1", "_r2"), (".R1", ".R2"), ("-R1", "-R2"), ("_1", "_2"), (".1", ".2"),
                     ("R1", "R2")):
        if bases[0].endswith(one) and bases[1] == bases[0][:-len(one)] + two and len(bases[0]) > len(one):
            return re.sub(r"[._-]$", "", bases[0][:-len(one)]) or label
    return label


def name_folder(staging: Path, names: Iterable[Path], waiting: Callable[[], None]) -> Path:
    """The finished folder gets the first of the names that is free; returns it. Windows does not rename a folder while a program
    has a file of it open, and OneDrive or an antivirus looks into new files at once: hours of cleaning were lost to that,
    and to a folder of this name that another cleaning made meanwhile."""
    names = iter(names)
    target = wanted = next(names)
    for _ in range(2 * HELD):
        while target is not None and target.exists():
            target = next(names, None)
        if target is None:
            raise Held(f"The reads are cleaned, but a folder {wanted} has appeared since the beginning. They are whole, in {staging}: give "
                       "this folder another name")
        try:
            rename_new(staging, target)
            return target
        except OSError as error:
            if target.exists():     # taken in this very instant
                continue
            if not isinstance(error, PermissionError):
                raise
            waiting()
        time.sleep(0.5)
        check_stop()
    raise Held(f"The reads are cleaned, but another program has a file of them open, and their folder could not get its name. "
               f"They are whole, in {staging}: rename this folder, or clean the reads again")


def command_clean(args) -> int:
    with ExitStack() as claim:      # the folder in the making is this program's (platform/unfinished.py)
        return _clean(args, claim)


def _clean(args, claim: ExitStack) -> int:
    from metapool.gui.samples import numbered, unique_labels
    samples, labels = read_samples(args)
    if not args.samples:  # a table names its samples itself
        labels = unique_labels([pair_label(label, first, second) if second is not None else label
                                for label, (first, second) in zip(labels, samples)])
    # how the files of each begin. «a/b» and «a:b» both give a_b, and Windows takes «Bee» and «bee» for one name: in the
    # one folder of all samples the second of them ended the cleaning, and what was cleaned was deleted.
    names = [file_label(label) for label in labels]
    if not args.per_sample:
        names = numbered(names, str.casefold)
        files: dict[str, str] = {}
        for label, name, (_, second) in zip(labels, names, samples):
            for file in ((f"{name}_R1", f"{name}_R2") if second is not None else (name,)):
                if file.casefold() in files:    # a pair «S» and a single file «S_R1»
                    raise Refused(f"The samples {files[file.casefold()]!r} and {label!r} would both have a file {file!r}: give one of "
                                  "them another name")
                files[file.casefold()] = label
    out = linux_path(args.out)
    if out.exists() and not args.per_sample:
        raise Refused(f"{out} exists: give a new folder")
    if args.per_sample and out.exists() and not out.is_dir():
        raise Refused(f"{out} is not a folder")
    root, package = bowtie2_package()
    hosts = hosts_folder(args)
    if not (hosts / args.host / "host.json").is_file():
        raise Refused(f"No host database {args.host} in {hosts} (metacleaner hosts)")
    manifest = host.load_host(hosts / args.host)  # every index file against its SHA-256
    need, have = host.search_memory_mb(manifest["index_bytes"], args.threads), available_mb()
    if need > have:
        raise Refused(f"Cleaning with host {args.host} needs about {need / 1024:.1f} GiB of memory; "
                      f"Linux has {have / 1024:.1f} GiB free. Close other jobs or use a PC with more memory")
    def new_report() -> dict:
        return {"schema_version": 1, "program": NAME, "version": display_version(), "version_pep440": __version__,
                "started_utc": datetime.now(timezone.utc).isoformat(), "threads": args.threads,
                "host": {key: manifest.get(key) for key in ("id", "organism", "accession", "kept", "source",
                                                            "selected", "extras", "phix", "warnings", "index_files")},
                "bowtie2": package, "settings": list(clean.SETTINGS), "samples": []}

    def publish(staging: Path, report: dict, names: Iterable[Path]) -> Path:
        """cleaning.json, everything flushed to the disk, then the folder appears whole, under the first name that is free."""
        report["finished_utc"] = datetime.now(timezone.utc).isoformat()
        report["totals"] = {key: sum(sample[key] for sample in report["samples"])
                            for key in ("records", "removed", "kept")}
        (staging / "cleaning.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n",
                                               encoding="utf-8")
        for path in staging.iterdir():
            with path.open("rb") as stream:
                os.fsync(stream.fileno())
        check_stop()        # asked to stop while the last reads were written: nothing of this is published
        return name_folder(staging, names, lambda: emit(
            args, "held", text="Another program holds a file of the results (OneDrive, an antivirus). Waiting…"))

    # --per-sample (the MetaCleaner window): --out is the results folder and
    # every sample gets a folder of its own (<label>_<date-time>) with its own
    # cleaning.json, published as soon as that sample is done. Otherwise --out is one
    # new folder for all samples, published when every sample is done.
    stamp, claims = datetime.now().strftime("%Y%m%d-%H%M%S"), claims_folder(args)
    if args.per_sample:
        out.mkdir(parents=True, exist_ok=True)
        staging, report = None, None
    else:
        staging = claim.enter_context(claimed(claims, out.parent / f".{out.name}.cleaning-{uuid.uuid4().hex[:12]}"))
        staging.mkdir(parents=True)
        report = new_report()
    published: list[str] = []
    try:
        for number, ((first, second), label, name) in enumerate(zip(samples, labels, names), 1):
            check_stop()
            emit(args, "sample", number=number, total=len(samples), label=label,
                 text=f"[{number}/{len(samples)}] {label}: cleaning…")
            if args.per_sample:
                claim.close()       # the sample before has its folder
                staging = claim.enter_context(claimed(claims, out / f".{name}.cleaning-{uuid.uuid4().hex[:12]}"))
                staging.mkdir()
                report = new_report()
            role1, role2 = ("R1", "R2") if second is not None else ("", "")
            out1 = staging / output_name(name, role1, first, "clean")
            out2 = staging / output_name(name, role2, second, "clean") if second is not None else None
            host1 = staging / output_name(name, role1, first, "host") if args.keep_host else None
            host2 = staging / output_name(name, role2, second, "host") if args.keep_host and second else None
            argv = clean.bowtie2_argv(root / "bin/bowtie2-align-s", hosts / args.host / manifest["index_prefix"],
                                      args.threads)
            log = staging / f".{name}.bowtie2.log"
            counts = clean.clean_sample(argv, first, second, out1, out2, host_first=host1, host_second=host2,
                                        stderr_path=log, check_cancelled=check_stop)
            log.unlink()
            digests = {path: clean.sha256(path) for path in (first, second) if path is not None}
            entry = {"label": label, "inputs": [{"path": str(path), "sha256": digest, "size_bytes": path.stat().st_size}
                                                for path, digest in digests.items()],
                     "trimming": find_trimming(first, second, digests.__getitem__),
                     "paired": second is not None, "pair_rule": counts["pair_rule"],
                     "short_read_rule": counts["short_read_rule"], "too_short_to_judge": counts["too_short_to_judge"],
                     "records": counts["records"], "removed": counts["removed"], "kept": counts["kept"],
                     "removed_share": round(counts["removed"] / counts["records"], 6) if counts["records"] else 0.0,
                     "outputs": [{"file": path.name, "sha256": clean.sha256(path), "size_bytes": path.stat().st_size}
                                 for path in (out1, out2, host1, host2) if path is not None],
                     "bowtie2_summary": counts["bowtie2_summary"]}
            report["samples"].append(entry)
            folder = None
            if args.per_sample:
                import re
                base = re.sub(r"[^A-Za-z0-9._-]+", "_", label).strip("._") or "sample"
                folder = publish(staging, report, chain([out / f"{base}_{stamp}"],
                                                        (out / f"{base}_{stamp}_{suffix}" for suffix in count(2))))
                published.append(str(folder))
                staging = None
            emit(args, "sample_done", number=number, total=len(samples), label=label, records=entry["records"],
                 removed=entry["removed"], kept=entry["kept"], folder=str(folder) if folder else None,
                 text=f"[{number}/{len(samples)}] {label}: {entry['records']:,} "
                      f"{'pairs' if entry['paired'] else 'reads'}, removed as host {entry['removed']:,} "
                      f"({entry['removed_share']:.2%}), kept {entry['kept']:,}")
        if not args.per_sample:
            publish(staging, report, [out])
            staging = None
    except Held:            # nothing is missing in it but its name
        raise
    except BaseException:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        raise
    if args.per_sample:
        emit(args, "done", out=str(out), folders=published,
             text=f"Cleaned samples, each in its own folder with cleaning.json: {', '.join(published)}")
    else:
        emit(args, "done", out=str(out), totals=report["totals"], text=f"Cleaned files and cleaning.json: {out}")
    return 0


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(prog="metacleaner", description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--version", action="version", version=f"{NAME} {display_version()}")
    cli.add_argument("--runtime", help="MetaPool runtime folder (default: $METAPOOL_RUNTIME, else the newest)")
    cli.add_argument("--hosts", help="host databases folder (default: <runtime>/hosts)")
    cli.add_argument("--json-progress", action="store_true", help="one JSON line per event")
    cli.add_argument("--stop-on-eof", action="store_true", help="stop when standard input closes (the window)")
    sub = cli.add_subparsers(dest="command", required=True)
    sub.add_parser("info", help="version, hosts folder, Bowtie2 package")
    hosts = sub.add_parser("hosts", help="list host databases")
    hosts.add_argument("--json", action="store_true")
    summary = sub.add_parser("summarize", help="what a genome FASTA holds and what would be kept")
    summary.add_argument("fasta")
    summary.add_argument("--keep-unplaced", action="store_true")
    summary.add_argument("--json", action="store_true")
    build = sub.add_parser("host-build", help="build a host database from a genome FASTA")
    build.add_argument("--fasta", required=True)
    build.add_argument("--id", required=True, help="Latin letters, digits, . _ -")
    build.add_argument("--organism", required=True)
    build.add_argument("--accession", required=True, help="assembly accession.version, e.g. GCF_003254395.2")
    build.add_argument("--keep-unplaced", action="store_true", help="also index unplaced scaffolds and contigs")
    build.add_argument("--extra", action="append", default=[], help="another FASTA to add whole (a second host, …)")
    build.add_argument("--no-phix", action="store_true", help="do not add PhiX174 (added by default)")
    build.add_argument("--threads", type=positive, default=max(1, (os.cpu_count() or 2) - 1))
    cleaning = sub.add_parser("clean", help="remove host reads from samples")
    cleaning.add_argument("--host", required=True)
    cleaning.add_argument("-1", dest="reads", action="append", default=[], help="reads (R1); repeat for more samples")
    cleaning.add_argument("-2", dest="mates", action="append", default=[], help="mates (R2), one per -1")
    cleaning.add_argument("--samples", help="table: label<TAB>R1[<TAB>R2]")
    cleaning.add_argument("--out", required=True, help="a new folder (with --per-sample: the results folder)")
    cleaning.add_argument("--per-sample", action="store_true",
                          help="every sample in its own new folder <label>_<date-time> inside --out")
    cleaning.add_argument("--keep-host", action="store_true", help="also save the removed (host) reads")
    cleaning.add_argument("--threads", type=positive, default=max(1, (os.cpu_count() or 2) - 1))
    return cli


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    if args.stop_on_eof:
        threading.Thread(target=watch_stdin, daemon=True).start()
    commands = {"info": command_info, "hosts": command_hosts, "summarize": command_summarize,
                "host-build": command_host_build, "clean": command_clean}
    signalled: list[int] = []

    def stop(signum, frame) -> None:
        """Ctrl+C, `kill` and a closed terminal stop the work as the window does; once more: at once."""
        if signalled:
            interrupt(signum, frame)
        signalled.append(signum)
        STOP.set()
    previous = on_stop_signals(stop)
    try:
        if args.command in {"hosts", "host-build", "clean"}:
            sweep(claims_folder(args))      # what a killed one of these left half-made
        return commands[args.command](args)
    except KeyboardInterrupt:
        message, code = STOPPED, EXIT_STOPPED
    except (Refused, FileExistsError, MemoryError, ValueError, clean.CleaningError, RuntimeError) as error:
        message, code = str(error), EXIT_REFUSED
    except Exception as error:  # a full disk, a gzip file cut short: the reason, not a traceback
        if os.environ.get("METAPOOL_DEBUG") == "1":
            raise
        message = str(error) if isinstance(error, (OSError, EOFError)) else f"{type(error).__name__}: {error}"
        code = EXIT_FAILED
    finally:
        restore_signals(previous)
    if signalled:  # Ctrl+C reaches Bowtie2 as well, and its end is not the reason
        message, code = STOPPED, EXIT_STOPPED
    if args.json_progress:
        print(json.dumps({"event": "refused", "message": message}, ensure_ascii=False), flush=True)
    print(f"{NAME}: {message}", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
