"""Inside WSL, for `Install-MetaPool.cmd --update`.

survey: the MetaPool runtimes of the account, their finished databases, the
jobs that are not completed (an update cannot resume them: they pin the old
runtime and database paths), and whether a MetaPool worker is running.

move: move finished databases from one or more runtimes to the new one. A
rename on one disk: nothing is copied, and the files keep their identity.
Failed build folders (hidden) stay. A name that an earlier source or the new
runtime already has stays where it is and is said ("left", it stopped the
whole move, and every later try too). A rename that fails brings the earlier ones
back. --names limits the move (used to move databases back when the new runtime
refuses them); without it, nothing moves from under a program that uses them.
"""
import argparse
import json
import os
from pathlib import Path

RUNTIME = "metapool-wsl-runtime-v"


def runtime_number(path):
    suffix = path.name[len(RUNTIME):]
    return int(suffix) if path.name.startswith(RUNTIME) and suffix.isdigit() else None


def databases(runtime):
    folder = runtime / "databases"
    if not folder.is_dir():
        return []
    return sorted(package.name for package in folder.iterdir()
                  if not package.name.startswith(".") and (package / "database.json").is_file())


def hosts(runtime):
    """MetaCleaner's host databases (docs/metacleaner_design.md): they go with the databases."""
    folder = runtime / "hosts"
    return sorted(package.name for package in folder.iterdir()
                  if not package.name.startswith(".") and (package / "host.json").is_file()) if folder.is_dir() else []


def references(runtime):
    """MetaGenus's prepared references (docs/amplicon_design.md): they go with the databases too."""
    folder = runtime / "references"
    return sorted(package.name for package in folder.iterdir()
                  if not package.name.startswith(".") and (package / "reference.json").is_file()) if folder.is_dir() else []


def held(runtime):
    """What an update takes along from a runtime: the databases, then "hosts/<id>" and "references/<id>"."""
    return [*databases(runtime), *("hosts/" + name for name in hosts(runtime)),
            *("references/" + name for name in references(runtime))]


def unfinished_runs(runtime):
    runs = []
    folder = runtime / "runs"
    for run in sorted(folder.iterdir()) if folder.is_dir() else []:
        try:
            state = json.loads((run / "state.json").read_text(encoding="utf-8")).get("state")
        except (OSError, ValueError, AttributeError):
            state = "unreadable"
        if state != "completed":
            runs.append({"run_id": run.name, "state": state})
    return runs


# convert_database writes a new database beside the old one, and
# check_last_letter runs Kaiju on every part: an update or detach must wait for both too
BUILDERS = (b"build_nr_euk", b"build_viruses", b"nr_euk_from_fmi", b"import_kaiju_index",
            b"convert_database", b"check_last_letter",
            b"kaiju-mkbwt", b"kaiju-mkfmi", b"kaiju-convertNR")


def running_builds(user_id=None):
    """Database builders, of any account: a detach or update must not stop them. On Linux itself only the
    account's own: an update stops nothing there, and nobody can end somebody else's build on a shared server."""
    return running_workers(user_id, BUILDERS)


# an analysis on the command line and MetaCleaner use a runtime's databases as the window's worker does;
# so does MetaGenus its references
WORKERS = (b"metapool.runtime.wsl_worker", b"metapool.cli", b"metapool.cleaner.cli", b"metapool.genus.cli")


def running_workers(user_id, needles=WORKERS):
    found = []
    for entry in Path("/proc").iterdir() if Path("/proc").is_dir() else []:
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            if user_id is not None and entry.stat().st_uid != user_id:
                continue
            command = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if any(needle in part for part in command for needle in needles):
            found.append(int(entry.name))
    return found


def command_of(pid: int, needles=BUILDERS) -> str:
    """A short form of a process's command for a refusal message (the user sees
    what to wait for; any command naming a builder counts, e.g. a pager open on the script).
    The program and the argument that names the builder: the bundled Python starts as
    ld-linux-x86-64.so.2 --library-path …, so the first arguments alone do not say it."""
    try:
        parts = [part for part in (Path("/proc") / str(pid) / "cmdline").read_bytes().split(b"\0") if part]
    except OSError:
        return f"process {pid}"
    return f"{short_command(parts, needles)} (pid {pid})"


def short_command(parts, needles=BUILDERS) -> str:
    """The program, then the first argument naming a builder; the program alone when it is the
    builder itself (kaiju-mkbwt, ./build_nr_euk.py), not "build_nr_euk.py build_nr_euk.py"."""
    named = [] if parts[:1] and any(needle in parts[0] for needle in needles) else \
        [part for part in parts[1:] if any(needle in part for needle in needles)][:1]
    names = [part.rsplit(b"/", 1)[-1].decode("utf-8", "replace") for part in parts[:1] + named]
    return " ".join(names)[:100]


def survey(home, builds_of=None):
    runtimes = []
    for path in sorted(home.glob(RUNTIME + "*"), key=lambda p: (runtime_number(p) is None, runtime_number(p) or 0)):
        number = runtime_number(path)
        if number is None or not path.is_dir():
            continue
        runtimes.append({"root": str(path), "number": number, "complete": (path / "worker-manifest.json").is_file(),
                         "databases": databases(path), "hosts": hosts(path), "references": references(path),
                         "unfinished_runs": unfinished_runs(path)})
    user = os.getuid() if hasattr(os, "getuid") else -1
    builds = running_builds(builds_of)
    return {"runtimes": runtimes, "running_workers": running_workers(user), "running_builds": builds,
            "running_build_commands": [command_of(pid) for pid in builds[:5]]}


def move(sources, destination, names=None):
    """The databases, MetaCleaner's host databases as "hosts/<id>" and MetaGenus's references as "references/<id>", of
    sources into destination, all or none: (moved, left), left being those whose name an earlier source or destination
    already has."""
    plan, left, taken = [], [], set()
    for source in sources:
        for name in held(source):
            if names is None or name in names:
                relative = name if "/" in name else "databases/" + name
                target = destination / relative
                if target in taken or os.path.lexists(target):
                    left.append((name, source))
                else:
                    taken.add(target)
                    plan.append((name, source, source / relative, target))
    done = []
    try:
        for _, _, package, target in plan:
            target.parent.mkdir(parents=True, exist_ok=True)
            os.rename(package, target)
            done.append((package, target))
    except BaseException as error:
        stayed = []
        for package, target in reversed(done):
            try:
                os.rename(target, package)
            except OSError as failed:           # the others still go back
                stayed.append(f"{target} ({failed})")
        if stayed:
            raise SystemExit(f"{error}. Moved, and could not be moved back: " + "; ".join(stayed)) from error
        raise
    return tuple([{"name": name, "from": str(source)} for name, source, *_ in rows] for rows in (plan, left))


def in_use(sources):
    """What works with the files of these runtimes now (an engine or a worker names them), or builds a database."""
    needles = tuple(os.fsencode(str(source)) + b"/" for source in sources)
    user = os.getuid() if hasattr(os, "getuid") else None
    return [command_of(pid, WORKERS + BUILDERS) for pid in running_workers(user, needles)] + \
           [command_of(pid) for pid in running_builds()]


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--survey", type=Path, metavar="HOME", help="List runtimes, databases, unfinished jobs, workers")
    cli.add_argument("--source", type=Path, action="append", default=[])
    cli.add_argument("--destination", type=Path)
    cli.add_argument("--names", nargs="*", help="Move only these databases")
    args = cli.parse_args()
    if args.survey is not None:
        print(json.dumps(survey(args.survey)))
        return
    if not args.source or args.destination is None:
        cli.error("--source and --destination are required to move")
    if args.names is None:
        # what was started since the installer's first look, minutes ago; the way back asks nothing
        busy = in_use(args.source)
        if busy:
            raise SystemExit("MetaPool, MetaCleaner, MetaGenus or a database build is at work with these databases ("
                             + "; ".join(busy[:5]) + "); close or finish it, then run this again. Nothing was moved")
    moved, left = move(args.source, args.destination, set(args.names) if args.names is not None else None)
    print(json.dumps({"moved": moved, "left": left}))


if __name__ == "__main__":
    main()
