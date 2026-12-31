"""Install MetaPool on a computer that runs Linux itself, offline and without administrator rights.

`./install.sh` checks the files of the release folder and runs this with the Python the release carries. In
the folder chosen for MetaPool's data (~/metapool-data, or --location DIR) it makes

- .local/share/metapool — the pinned Linux packages: Kaiju's builds and tools, MetaPool's own programs, Bowtie2;
- metapool-wsl-runtime-v1 — the runtime: MetaPool's worker with its own Python, the databases, the jobs. The
  name is the one the runtime has inside Windows' WSL: it is the same runtime.

Then it starts the worker once, reads its database list and selects it for this folder (wsl-worker.json).
Nothing else is written; to remove MetaPool, delete the two folders. The data folder is a new or empty one, for
this account alone (mode 700).

--update: a newer MetaPool in a new folder. A runtime with the next number is installed beside the present one,
the packages this release adds are added, and the databases (MetaCleaner's host databases and MetaGenus's references
too) move into the new runtime (a rename, nothing is copied). If the new runtime then does not answer, the databases
go back. Jobs stay with the old runtime.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
from install_new_pc import (build_running, confirm_unfinished, held, new_log_folder, say_left,  # noqa: E402
                            select_worker)
import install_new_pc_linux as packages  # noqa: E402
import install_wsl_worker  # noqa: E402
import move_databases_linux as databases  # noqa: E402
from metapool.engines.kaiju.registry import sha256_file  # noqa: E402
from metapool.genus.tools import itsx_here  # noqa: E402
from metapool.platform import native  # noqa: E402
from metapool.results.kaiju_outputs import draws_charts  # noqa: E402

GIB = 1024 ** 3
ROOM = 3 * GIB          # the packages unpacked beside their copy, and the runtime
README = """This folder holds MetaPool's databases, jobs and Linux programs.
It was made by MetaPool's installer; the program itself is in another folder:
{program}
To remove MetaPool, delete both folders.
"""


STILL_OPEN = "MetaPool, MetaCleaner or MetaGenus is still running (a window or a command); close it, then update again."


class InstallError(RuntimeError):
    pass


def say(text):
    print(text, flush=True)


def prepare_home(value, *, update):
    """The folder for MetaPool's data, without links in its path, on a file system that keeps owners and rights."""
    home = Path(value).expanduser().resolve()
    dividers = native.dividers(home)
    if dividers:
        raise InstallError(f"The full name of the folder has {' and '.join(dividers)}: {home}. MetaPool's programs divide "
                           "their lists of files there. Choose a folder without: --location DIR")
    if ROOT == home or ROOT in home.parents:
        raise InstallError("Choose a folder outside the MetaPool program folder: the next version replaces that one")
    if not home.exists():
        if update:
            raise InstallError(f"There is no {home}. Give the folder of your MetaPool data: --update --location DIR")
        home.mkdir(parents=True)
    try:
        native.account(home)
    except ValueError as error:
        raise InstallError(str(error)) from error
    ours = (home / ".local/share/metapool").is_dir() or bool(databases.survey(home)["runtimes"])
    if not ours:
        if any(entry.name != "lost+found" for entry in home.iterdir()):
            raise InstallError(f"{home} holds other files. Choose a new or an empty folder, for example {home / 'metapool'}")
        home.chmod(0o700)
    elif home.stat().st_mode & 0o022:
        raise InstallError(f"Other accounts may write in {home}, where MetaPool's programs are. "
                           f"Take that right away first: chmod go-w '{home}'")
    probe = home / (".metapool-check-" + uuid.uuid4().hex)
    try:
        probe.write_text("#!/bin/sh\nexit 0\n", encoding="ascii", newline="\n")
        probe.chmod(0o600)
        plain = probe.stat()
        probe.chmod(0o700)
        kept = plain.st_uid == os.getuid() and plain.st_mode & 0o777 == 0o600 and os.access(probe, os.X_OK)
    except OSError as error:
        raise InstallError(f"Cannot write in {home}: {error}") from error
    finally:
        probe.unlink(missing_ok=True)
    if not kept:
        raise InstallError(f"{home} is on a disk that does not keep Linux owners and rights, or does not let programs "
                           "run (exFAT, NTFS, noexec). Choose a folder on a Linux file system: ext4, xfs or btrfs")
    free = shutil.disk_usage(home).free
    if free < ROOM:
        raise InstallError(f"{home} has {free / GIB:.1f} GiB free; MetaPool itself needs {ROOM // GIB} GiB, and a "
                           "database tens to hundreds of GiB more. Choose a larger disk: --location DIR")
    return home


def add_packages(home):
    """The release's Linux packages in the store; those already there must be the release's own."""
    lock = json.loads((ROOT / "linux/linux-packages-lock.json").read_text(encoding="utf-8"))
    archive = ROOT / "linux" / lock["archive"]
    if sha256_file(archive) != lock["archive_sha256"]:
        raise InstallError("The Linux packages of this folder differ from their pin; unpack the archive again")
    store = home / ".local/share/metapool"
    store.mkdir(parents=True, exist_ok=True)
    return lock, store, packages.add_missing(lock, archive, store)


def new_runtime(target, lock, store):
    """A new immutable runtime with this release's worker; its configuration."""
    tools = {key: str(store / spec["path"]) for key, spec in lock["tools"].items()}
    krona = ["--krona", tools["krona"]] if draws_charts(Path(tools["krona"])) else []
    receipt = install_wsl_worker.install([
        "--destination", str(target), "--engines-root", str(store / "engines/kaiju"),
        "--distribution", native.NATIVE, "--user", native.account_name(os.getuid()),
        "--python-bundle", str(ROOT / "linux/python"), "--helpers", tools["helpers"], *krona,
        "--greedy-build", lock["builds"]["greedy"], "--mem-build", lock["builds"]["mem"],
        "--mpmem", tools["mpmem"], "--mpgreedy", tools["mpgreedy"]])
    return receipt["config"], bool(krona)


def unused(entry):
    """A runtime nothing was ever put in or done with: what an installation cut short leaves."""
    root = Path(entry["root"])
    return not entry["complete"] and not any(
        any(folder.iterdir()) for folder in (root / name for name in ("databases", "hosts", "references", "runs"))
        if folder.is_dir())


def install(args, log, summary):
    home = prepare_home(args.location, update=args.update)
    os.environ["HOME"] = str(home)      # what this starts looks for the packages there, as the window's worker does
    summary["home"] = str(home)
    import fcntl            # Linux only; the unit tests read this file on Windows too
    alone = os.open(home, os.O_RDONLY)      # for the life of this process: one installation at a time
    try:
        fcntl.flock(alone, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
        raise InstallError(f"Another installation is working in {home}; wait until it ends") from error
    found = databases.survey(home, os.getuid())
    present = [entry for entry in found["runtimes"] if entry["complete"]]
    sources = [entry for entry in found["runtimes"] if held(entry)]
    if args.update:
        if found["running_workers"]:
            raise InstallError(STILL_OPEN)
        if found["running_builds"]:
            raise build_running(found)
        if not present:
            raise InstallError(f"No MetaPool in {home}. Give the folder of your MetaPool data with --location, or "
                               "install without --update")
        confirm_unfinished([entry for entry in found["runtimes"] if entry in sources or entry is present[-1]],
                           args.accept_unfinished, summary)
    elif not all(unused(entry) for entry in found["runtimes"]):
        raise InstallError(f"MetaPool is already installed in {home} ({Path(found['runtimes'][-1]['root']).name}). "
                           "For a newer version: ./install.sh --update")
    # a first installation cut short (the terminal closed, a power cut) left a runtime without its manifest,
    # and then neither this installer nor --update went on. This process holds the folder: nobody else makes one.
    for entry in found["runtimes"]:
        if unused(entry):
            shutil.rmtree(entry["root"], ignore_errors=True)
    say(f"2/4 Adding MetaPool's Linux programs to {home}…")
    lock, store, summary["linux_packages"] = add_packages(home)
    say("3/4 Installing the worker with its own Python…")
    number = max((entry["number"] for entry in found["runtimes"]), default=0) + 1
    target = home / f"{databases.RUNTIME}{number}"

    def move():
        # what could have been opened since the first look, minutes ago; the new runtime's own worker runs now
        old = tuple(os.fsencode(entry["root"]) + b"/" for entry in found["runtimes"])
        if databases.running_workers(os.getuid(), old) or databases.running_builds(os.getuid()):
            raise InstallError(STILL_OPEN)
        try:
            # the newest first: where two runtimes have a database of the same name, its own moves
            moved, left = databases.move([Path(entry["root"]) for entry in reversed(sources)], target)
        except SystemExit as error:
            raise InstallError(str(error)) from error
        summary.update(moved_databases=moved, left_databases=left)
        say_left(left)
        return moved

    def move_back(moved):
        failed = []
        for origin in sorted({entry["from"] for entry in moved}):
            names = {entry["name"] for entry in moved if entry["from"] == origin}
            try:
                databases.move([target], Path(origin), names)
            except (OSError, SystemExit) as error:      # the others still go back
                failed.append(f"{', '.join(sorted(names))}: {error}")
        summary["moved_back"] = moved
        if failed:
            raise InstallError(f"Databases that stayed in {target}: " + "; ".join(failed))

    try:
        config, krona = new_runtime(target, lock, store)
        if not args.update:
            try:
                with (home / "README.txt").open("x", encoding="utf-8") as stream:
                    stream.write(README.format(program=ROOT))
            except FileExistsError:
                pass
        say("4/4 Starting it once…")
        listed = select_worker(config, log, summary, move=move if sources else None, move_back=move_back)
    except BaseException:
        # A runtime that never answered is removed: the next attempt must not take it for an installed MetaPool.
        # This process made it, no window knew it, and what it was given went back above; else it stays: anything at all
        # in its databases or jobs keeps it, not only what a survey would list.
        if target.is_dir() and unused({"root": str(target), "complete": False}):
            shutil.rmtree(target, ignore_errors=True)
        raise
    say("")
    lost = [text for works, text in ((krona, "the Krona charts are left out"),
                                     (itsx_here(), "MetaGenus cannot cut the ITS region out of the reads of fungi")) if not works]
    if lost:
        say(f"Note: this Linux has no perl, or a perl without its usual modules, so {', and '.join(lost)}. "
            f"Install perl, then run ./install.sh --update --location '{home}'.")
    say("Done. Databases: " + (", ".join(listed) or "none yet") + ".")
    say("Open ./MetaPool, or use the command line: tools/metapool --help")


def main():
    cli = argparse.ArgumentParser(prog="./install.sh", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--location", default="~/metapool-data", metavar="DIR",
                     help="the folder for databases, jobs and Linux programs, on a disk with room for the databases "
                          "(default: ~/metapool-data)")
    cli.add_argument("--update", action="store_true", help="a newer MetaPool: its databases move to this version")
    cli.add_argument("--accept-unfinished", action="store_true", help="update although some jobs are not completed")
    args = cli.parse_args()
    os.umask(0o077)
    if (ROOT / "wsl-worker.json").is_file() and not args.update:
        raise SystemExit("This folder's MetaPool is already installed: open ./MetaPool. To install it again beside "
                         "the present version: ./install.sh --update")
    log = new_log_folder(ROOT / "work")
    summary = {"passed": False, "update": args.update}
    try:
        install(args, log, summary)
        return 0
    except (InstallError, OSError, RuntimeError, ValueError) as error:
        summary["error"] = f"{type(error).__name__}: {error}"
        print(f"\nNot installed: {error}\nWhat was done is in {log}", file=sys.stderr)
        return 1
    finally:
        (log / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
