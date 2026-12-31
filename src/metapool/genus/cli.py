"""MetaGenus on the command line, inside MetaPool's Linux system.

  metagenus info
  metagenus primers
  metagenus references
  metagenus prepare-reference --fasta SILVA_144_SSURef_NR99_tax_silva_trunc.fasta.gz --pair V3-V4
  metagenus cut-reference --reference silva-144 --pair V4
  metagenus check --samples samples.tsv --reference silva-144 --pair V3-V4
  metagenus run   --samples samples.tsv --reference silva-144 --pair V3-V4 --out results --name bees

Three markers: the 16S gene (bacteria and archaea; SILVA, GTDB, Greengenes2), the 18S gene (eukaryotes; PR2's file taxo_long) and the ITS
region (fungi; UNITE's release for UTAX and SINTAX with all eukaryotes). The primers say which one the reads are of, and the reference
must be of the same. One of the ITS is not cut for primers: prepare it without --pair.

samples.tsv is a table with a line of titles: sample, reads1, reads2, group, run, control (the last three may be
missing; control: yes for a negative control). The files of a few samples can be given as -1 R1 -2 R2 instead. Windows paths
(C:\\dir\\file) work. MetaGenus downloads nothing: a reference is prepared once from a database file you have, and lies in
<runtime>/references.

«run» looks at the reads first, as «check» does, and does not begin when something is wrong. It leaves one new folder
<name>_<date-time> in --out: report.html, the tables, run.json with every version, setting and SHA-256, and commands.sh, the same
by hand. The folder appears only when everything is done.
Exit status: 0 done, 1 failed, 2 refused or stopped by the window, 130 stopped (Ctrl+C, `kill`, a closed terminal).
"""

from __future__ import annotations

import argparse
from dataclasses import fields
import json
import os
from pathlib import Path
import sys
import threading

from metapool import display_version
from metapool.cli import Refused, default_runtime, linux_path
from metapool.genus import NAME, analysis, primers, reference, samples
from metapool.genus.genes import GENES
from metapool.genus.route import Sample, Settings
from metapool.genus.tools import Programs
from metapool.genus.words import GenusError, Text, joined
from metapool.platform.process import ProcessCancelled, ProcessRunner, interrupt, on_stop_signals, restore_signals

STOP = threading.Event()
STOPPED = "Stopped as requested; nothing unfinished was published"
EXIT_FAILED, EXIT_REFUSED, EXIT_STOPPED = 1, 2, 130


def watch_stdin() -> None:
    """--stop-on-eof: the window closes our stdin to stop (as in cleaner/cli.py, which says why it reads the descriptor)."""
    try:
        while os.read(0, 4096):
            pass
    except OSError:
        pass
    STOP.set()


def check_stop() -> None:
    if STOP.is_set():
        raise ProcessCancelled(STOPPED)


def emit(args, event: str, text: Text | None = None, **values) -> None:
    if args.json_progress:
        print(json.dumps({"event": event, **({"text": text.shown(args.language)} if text else {}), **values}, ensure_ascii=False), flush=True)
    elif text and not values.get("share") and (shown := text.shown(args.language)) != getattr(args, "said", None):
        args.said = shown
        print(shown, flush=True)


def runtime(args) -> Path:
    return linux_path(args.runtime) if args.runtime else default_runtime()


def references(args) -> Path:
    return linux_path(args.references) if args.references else runtime(args) / "references"


def programs(args) -> Programs:
    return Programs(ProcessRunner(cancel_event=STOP, memory_limit_mb=getattr(args, "memory_mb", None)))


def chosen_pair(args, key: str, gene: str) -> primers.Pair:
    """A pair as the options say it. Of several pairs the sequences and the lengths are those of the user's own; `gene` is what the
    reference is of, for these."""
    if isinstance(args.pair, list) and primers.CUSTOM in args.pair and key != primers.CUSTOM:
        return primers.pair(key)
    own = {"gene": gene, "region": args.region, "at_the_ends": args.at_the_ends} if key == primers.CUSTOM else {}
    return primers.pair(key, args.forward or "", args.reverse or "", args.shortest, args.longest, **own)


def one_reference(args) -> tuple[Path, dict]:
    folder = references(args) / args.reference
    if not reference.ID.fullmatch(args.reference) or not (folder / "reference.json").is_file():
        raise GenusError("There is no reference {name}. Prepare one first", name=args.reference)
    return folder, reference.load(folder)


# --- the commands --------------------------------------------------------------------------------------------------

def command_info(args) -> int:
    print(json.dumps({"program": NAME, "version": display_version(), "references": str(references(args)),
                      "programs": programs(args).packages}, indent=2, ensure_ascii=False))
    return 0


def command_primers(args) -> int:
    for pair in primers.PAIRS.values():
        print(f"{pair.key}\t{pair.gene}\t{pair.names}\t{pair.forward}\t{pair.reverse}\t{pair.shortest}-{pair.longest}")
    return 0


def command_references(args) -> int:
    found = reference.listed(references(args))
    if args.json:
        print(json.dumps(found, ensure_ascii=False))
    elif not found:
        print("No references yet: metagenus prepare-reference --fasta DATABASE --pair V3-V4")
    for item in [] if args.json else found:
        print(f"{item['id']}\t{item['gene']}\t{item['name']} {item['version']}\t{', '.join(item['files'])}\t{item['files']['whole']['sequences']:,} sequences")
    return 0


def command_suggest(args) -> int:
    print(json.dumps(reference.suggest(linux_path(args.fasta), linux_path(args.table) if args.table else None, args.language), ensure_ascii=False))
    return 0


def command_prepare(args) -> int:
    source, table = linux_path(args.fasta), linux_path(args.table) if args.table else None
    for path in (source, table):
        if path and not path.is_file():
            raise GenusError("There is no file {file}", file=str(path))
    known = reference.suggest(source, table, args.language)
    about = {key: getattr(args, key) or known.get(key, "") for key in ("name", "version", "source", "licence", "citation")}
    target = reference.prepare(programs(args), source, references(args), args.id or known.get("id", ""), about,
                               [chosen_pair(args, key, args.gene or known["gene"]) for key in args.pair], table=table, fields=args.fields,
                               gene=args.gene, threads=args.threads,
                               check=check_stop, say=lambda text, share: emit(args, "step", text, share=share))
    emit(args, "done", Text("The reference {name} is ready", name=target.name), reference=reference.load(target))
    return 0


def command_cut(args) -> int:
    folder, _ = one_reference(args)
    for key in args.pair:
        manifest = reference.load(folder)
        pair = chosen_pair(args, key, manifest["gene"])
        if pair.gene != "ITS" and reference.used(manifest, pair) == reference.WHOLE:   # add_cut refuses a second one like it, and the ITS
            emit(args, "step", Text("Cutting the reference to the region {region}…", region=reference.cut_name(manifest["files"], pair)))
        reference.add_cut(programs(args), folder, pair, threads=args.threads, check=check_stop)
    emit(args, "done", Text("The reference {name} is ready", name=folder.name), reference=reference.load(folder))
    return 0


def the_job(args) -> tuple[analysis.Job, dict]:
    folder, manifest = one_reference(args)
    settings = Settings(chosen_pair(args, args.pair, manifest["gene"]),
                        **{item.name: getattr(args, item.name) for item in fields(Settings) if item.name != "pair"})
    return analysis.Job(getattr(args, "name", "") or settings.pair.gene, read_samples(args), settings, folder,
                        linux_path(getattr(args, "out", None) or "."), runtime(args) / "genus-work", args.threads, args.memory_mb,
                        args.language, not getattr(args, "no_krona", False)), manifest


def tell(args, found: analysis.Findings) -> None:
    lists = {name: [text.shown(args.language) for text in getattr(found, name)] for name in ("problems", "warnings")}
    if args.json_progress:
        emit(args, "findings", samples=found.samples, **lists)
        return
    print("sample\tprimers_found\tread_letters")
    for one in found.samples:
        print(f"{one['label']}\t" + (f"{100 * one['primers']:.0f}%\t{'/'.join(map(str, one['lengths']))}" if "primers" in one else "-\t-"))
    for text in found.problems:
        print(Text("Problem: {text}", text=text).shown(args.language))
    for text in found.warnings:
        print(Text("Note: {text}", text=text).shown(args.language))


def command_check(args) -> int:
    job, manifest = the_job(args)
    found = analysis.ready(job, manifest, check_stop)
    tell(args, found)
    return EXIT_REFUSED if found.problems else 0


def command_run(args) -> int:
    job, manifest = the_job(args)
    if job.out.exists() and not job.out.is_dir():
        raise GenusError("{folder} is not a folder", folder=str(job.out))
    tools = programs(args)
    emit(args, "step", Text("Looking at the reads…"))
    found = analysis.ready(job, manifest, check_stop)
    tell(args, found)
    if found.problems:
        raise GenusError("The analysis does not begin: {reasons}", reasons=joined(found.problems, ". "))
    folder, record = analysis.run(job, tools, found, manifest, check_stop, lambda text, share: emit(args, "step", text, share=share))
    total = {key: sum(sample["counts"][key] for sample in record["samples"]) for key in ("reads", "kept")}
    asvs = record["sequences"]["asvs_kept"]
    emit(args, "done", Text("Done: {asvs} ASVs, {kept} of {reads} reads kept", asvs=asvs, **total), folder=str(folder), asvs=asvs, **total)
    if not args.json_progress:
        print(folder)
    return 0


# --- the samples ---------------------------------------------------------------------------------------------------

def read_samples(args) -> list[Sample]:
    if bool(args.samples) == bool(args.reads):
        raise Refused("Give the samples as --samples TABLE, or as -1 R1 -2 R2 for each")
    return samples.checked(samples.read(linux_path(args.samples), linux_path) if args.samples else _from_files(args.reads, args.mates))


def _from_files(reads: list[str], mates: list[str]) -> list[Sample]:
    from metapool.cleaner.cli import pair_label
    from metapool.gui.samples import split_suffix, unique_labels
    if mates and len(mates) != len(reads):
        raise Refused("Every -1 needs its -2 (or give no -2 at all)")
    ones, twos = [linux_path(path) for path in reads], [linux_path(path) for path in mates]
    labels = [(split_suffix(path.name) or (path.stem, ""))[0] for path in ones]
    if twos:
        labels = [pair_label(label, one, two) for label, one, two in zip(labels, ones, twos)]
    found = [samples.located(list(texts), linux_path, Path()) for texts in (zip(reads, mates) if twos else zip(reads))]
    return [Sample(label, files, given=given) for label, (files, given) in zip(unique_labels(list(map(samples.label, labels))), found)]


# --- the line ------------------------------------------------------------------------------------------------------

def positive(text: str) -> int:
    if int(text) < 1:
        raise ValueError
    return int(text)


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(prog="metagenus", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--version", action="version", version=f"{NAME} {display_version()}")
    cli.add_argument("--runtime", help="MetaPool runtime folder (default: $METAPOOL_RUNTIME, else the newest)")
    cli.add_argument("--references", help="folder of the references (default: <runtime>/references)")
    cli.add_argument("--language", default="en", help="language of the messages and of report.html (en, ru, …)")
    cli.add_argument("--json-progress", action="store_true", help="one JSON line per event")
    cli.add_argument("--stop-on-eof", action="store_true", help="stop when standard input closes (the window)")
    sub = cli.add_subparsers(dest="command", required=True)
    threads = max(1, (os.cpu_count() or 2) - 1)

    def primer_options(command, many: bool) -> None:
        if many:
            command.add_argument("--pair", action="append", default=[], help="cut it for this pair of primers (metagenus primers); repeat for more")
        else:
            command.add_argument("--pair", required=True, help="the pair of primers (metagenus primers), or custom")
        command.add_argument("--forward", help="--pair custom: the forward primer")
        command.add_argument("--reverse", help="--pair custom: the reverse primer")
        command.add_argument("--shortest", type=int, help="the shortest length between the primers")
        command.add_argument("--longest", type=int, help="the longest length between the primers")
        command.add_argument("--region", default="", choices=["", *primers.ITS_REGIONS], help="--pair custom, for the ITS: what they copy "
                             "(ITS: from the 18S gene to the 28S)")
        command.add_argument("--at-the-ends", action="store_true", help="--pair custom, for the ITS: the primers stand at the ends of the "
                             "region itself, and the reads have nothing of the genes beside it")
        command.add_argument("--threads", type=positive, default=threads)
        command.add_argument("--memory-mb", type=positive, help="stop when the programs use more memory than this")
    sub.add_parser("info", help="version, folder of the references, packages")
    sub.add_parser("primers", help="list the known pairs of primers")
    listed = sub.add_parser("references", help="list the prepared references")
    listed.add_argument("--json", action="store_true")
    suggest = sub.add_parser("suggest", help="what a database file is, as far as its headers and name say")
    prepare = sub.add_parser("prepare-reference", help="prepare a reference from a database file")
    for command in (suggest, prepare):
        command.add_argument("--fasta", required=True, help="the sequences with their places (.fasta, .fasta.gz)")
        command.add_argument("--table", help="the table of names, for a database that keeps them apart")
    prepare.add_argument("--fields", default="", help="for an unknown form: a letter for every field between the semicolons, d k p c o f g s, - for none")
    prepare.add_argument("--gene", default="", choices=["", *GENES], help="what the database is of (known by its first names, if these are usual)")
    prepare.add_argument("--id", help="short name (Latin letters, digits, . _ -)")
    for name, text in (("name", "name of the database"), ("version", "its version"), ("source", "where it is from"), ("licence", "its licence"),
                       ("citation", "the paper to cite")):
        prepare.add_argument(f"--{name}", help=text + " (known for the files of SILVA, PR2 and UNITE)")
    primer_options(prepare, True)
    cut = sub.add_parser("cut-reference", help="cut a prepared reference for more primers")
    cut.add_argument("--reference", required=True)
    primer_options(cut, True)
    for name, text in (("check", "look at the reads, change nothing"), ("run", "the whole analysis")):
        command = sub.add_parser(name, help=text)
        command.add_argument("--samples", help="table with titles: " + ", ".join(samples.TITLES))
        command.add_argument("-1", dest="reads", action="append", default=[], help="reads (R1); repeat for more samples")
        command.add_argument("-2", dest="mates", action="append", default=[], help="mates (R2), one per -1")
        command.add_argument("--reference", required=True, help="short name of a prepared reference")
        primer_options(command, False)
        if name == "run":
            command.add_argument("--out", required=True, help="folder of results; the analysis gets a new one in it")
            command.add_argument("--name", default="", help="name of the analysis")
            command.add_argument("--no-krona", action="store_true", help="no Krona chart")
        for item in fields(Settings):
            if item.name == "pair":
                continue
            option, text = item.name.replace("_", "-"), item.metadata["text"]
            if len(item.metadata["genes"]) < len(GENES):
                text = f"{', '.join(item.metadata['genes'])}: {text}"
            if isinstance(item.default, bool):
                command.add_argument(f"--no-{option}" if item.default else f"--{option}", dest=item.name, default=item.default,
                                     action="store_false" if item.default else "store_true", help=("do not " if item.default else "") + text)
            else:
                limits = f" ({item.metadata['low']}-{item.metadata['high']}; usual: {item.default})" if item.default != "" else ""
                command.add_argument(f"--{option}", dest=item.name, type=type(item.default), default=item.default, help=(text + limits).replace("%", "%%"))
    return cli


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    from metapool.gui.i18n import LANGUAGES, translate_runtime
    if args.language not in LANGUAGES:
        args.language = "en"
    for name in [name for name in os.environ if name.startswith(("PYTHON", "LD_"))]:
        del os.environ[name]  # ours; the programs get none of it
    if args.stop_on_eof:
        threading.Thread(target=watch_stdin, daemon=True).start()
    commands = {"info": command_info, "primers": command_primers, "references": command_references, "suggest": command_suggest,
                "prepare-reference": command_prepare, "cut-reference": command_cut, "check": command_check, "run": command_run}
    signalled: list[int] = []

    def stop(signum, frame) -> None:
        if signalled:
            interrupt(signum, frame)
        signalled.append(signum)
        STOP.set()
    previous = on_stop_signals(stop)
    try:
        return commands[args.command](args)
    except KeyboardInterrupt:
        message, code = STOPPED, EXIT_STOPPED
    except GenusError as error:
        message, code = error.shown(args.language), EXIT_REFUSED
    except (Refused, ValueError, ProcessCancelled) as error:
        message, code = str(error), EXIT_REFUSED
    except Exception as error:  # a full disk, a mistake of ours: the reason, not a traceback
        if os.environ.get("METAPOOL_DEBUG") == "1":
            raise
        message = str(error) if isinstance(error, (OSError, EOFError, RuntimeError)) else f"{type(error).__name__}: {error}"
        message, code = translate_runtime(message, args.language), EXIT_FAILED
    finally:
        restore_signals(previous)
    if signalled or STOP.is_set():
        message, code = STOPPED, EXIT_STOPPED if signalled else EXIT_REFUSED
    if message == STOPPED:
        message = Text("Stopped as requested; nothing unfinished was published").shown(args.language)
    if args.json_progress:
        print(json.dumps({"event": "refused", "message": message}, ensure_ascii=False), flush=True)
    print(f"{NAME}: {message}", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
