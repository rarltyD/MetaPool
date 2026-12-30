"""Install MetaPool's Linux part on a new Windows PC, offline, in one run.

Started by Install-MetaPool.cmd with the bundled Python. Steps:
1. checks that WSL itself is present (it is never installed or updated here);
2. imports the bundled, SHA-pinned Ubuntu 24.04 image as a new distribution;
3. as root: creates the ordinary MetaPool account and unpacks the pinned
   Kaiju/helper/Krona packages (scripts/install_new_pc_linux.py);
4. as that account: installs a new pinned worker runtime
   (scripts/install_wsl_worker.py), checks its receipt, probes it and selects
   it for this MetaPool folder.
An existing distribution, account, store or runtime is never replaced. Logs go
to work/install-<time>/ inside this folder.

--update: for a PC that already has the MetaPool system. Skips steps 2-3. Stops
while a MetaPool window (worker) is open, and asks before jobs that are not
completed become impossible to resume. Adds this release's Linux packages the
system lacks (an installed one must equal its pin), installs the worker of this
folder as a new runtime next to the old ones and probes it, then moves the
finished databases of the runtime this folder uses (in a new folder: of the
newest that holds any; source_runtime) and of any newer, never activated one
into it — a rename, nothing is rebuilt — and checks the database list again. If
anything after the move fails, the databases are moved back and the old runtime
stays active. Two installers never work at once (only_installer).
"""
import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))  # -I leaves the script folder out
import portable_disk as disk  # noqa: E402
from metapool.platform.wsl import decode_wsl_output, probe_wsl
from metapool.platform.wsl_client import WslJobController, load_worker_config
from metapool.platform.wsl_installation import activate_worker_config, remember_worker_config
from metapool.runtime.wsl_worker import canonical_hash, validate_linux_user

LINUX = ROOT / "linux"
DISTRIBUTION = "MetaPool-Ubuntu-24.04"
USER = "metapool"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class InstallError(RuntimeError):
    pass


def say(text):
    print(text, flush=True)


def new_log_folder(work, stamp=None):
    """work/install-<time>, a new folder for each run. Two runs in the same second (a refused
    --attach and the retry with --replace-missing) get install-<time>-2, -3… (the
    second run stopped with FileExistsError before it did anything)."""
    stamp = stamp or time.strftime("%Y%m%d-%H%M%S")
    work.mkdir(parents=True, exist_ok=True)
    for number in range(1, 1000):
        folder = work / ("install-" + stamp + ("" if number == 1 else f"-{number}"))
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            continue
    raise InstallError(f"Too many installer runs at {stamp} in {work}")


def build_running(found):
    """The refusal of --update/--detach while a database build or check runs; it names the
    processes found (before, a fixed list that missed e.g. import_kaiju_index)."""
    commands = "; ".join(found.get("running_build_commands") or []) or (
        "Build-nr_euk, Build-viruses, nr_euk_from_fmi, import_kaiju_index, convert_database, check_last_letter, "
        "kaiju-mkbwt/mkfmi/convertNR")
    return InstallError(f"A database build or check is running in this system ({commands}); let it finish or "
                        "stop it in its own window, then run this again. Nothing was changed.")


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def run(argv, log, *, timeout):
    """Run one WSL command; keep its output in the install log folder."""
    started = time.monotonic()
    result = subprocess.run(argv, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
                            shell=False, creationflags=NO_WINDOW)
    stdout, stderr = decode_wsl_output(result.stdout), decode_wsl_output(result.stderr)
    (log.parent / (log.name + ".stdout.txt")).write_text(stdout, encoding="utf-8")
    (log.parent / (log.name + ".stderr.txt")).write_text(stderr, encoding="utf-8")
    (log.parent / (log.name + ".json")).write_text(json.dumps(
        {"argv": argv, "exit_code": result.returncode, "seconds": round(time.monotonic() - started, 1)},
        ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if result.returncode:
        tail = (stderr.strip() or stdout.strip()).splitlines()[-3:]
        raise InstallError(f"Step {log.name} failed (exit {result.returncode}): " + " | ".join(tail))
    return stdout


def only_installer(name="Local\\MetaPool-installer"):
    """One installer at a time for this Windows user: two could move the same databases, or one could
    unregister the name the other has just given to a disk. Windows frees it when this process ends."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
    handle = kernel32.CreateMutexW(None, 0, name)
    if handle and ctypes.get_last_error() == 183:       # ERROR_ALREADY_EXISTS
        raise InstallError("Another MetaPool installation is at work on this PC (another window of Install-MetaPool.cmd?); "
                           "wait until it ends, then run this again. Nothing was changed.")
    return handle


def answered_yes(question):
    try:
        return input(question).strip() == "YES"
    except EOFError:  # no console to answer in: the same as "no"
        return False


def confirm_unfinished(runtimes, accepted, summary):
    """Jobs that are not completed pin the paths of their databases: moved, they cannot be resumed. Said for every
    runtime whose databases move (for one of them only), and agreed to with a YES."""
    unfinished = [entry for runtime in runtimes for entry in runtime["unfinished_runs"]]
    if not unfinished:
        return
    say("Jobs that are not completed cannot be resumed after the update: "
        + ", ".join(f"{entry['run_id']} ({entry['state']})" for entry in unfinished))
    if not accepted and not answered_yes("Type YES to update anyway: "):
        raise InstallError("Update stopped before any change; finish or export those jobs first.")
    summary["unfinished_runs_left"] = unfinished


def install_worker(args, wsl, log, summary, mount, packages_lock, linux_root, *, move=None, move_back=None):
    """Install the worker of this folder as linux_root, probe it and select it.

    move() runs only after the new worker answered; if anything then fails,
    move_back(moved) undoes it and the previous selection stays active.
    """
    home = "/home/" + USER
    store = home + "/.local/share/metapool"
    user = [wsl.executable, "--distribution", args.distribution, "--user", USER, "--exec"]
    tools = {key: store + "/" + spec["path"] for key, spec in packages_lock["tools"].items()}
    output = run([*user, "/usr/bin/timeout", "--kill-after=5s", "600s", "/usr/bin/python3", "-B",
                  mount + "/scripts/install_wsl_worker.py", "--distribution", args.distribution,
                  "--destination", linux_root, "--engines-root", store + "/engines/kaiju", "--user", USER,
                  "--helpers", tools["helpers"], "--krona", tools["krona"],
                  "--greedy-build", packages_lock["builds"]["greedy"],
                  # MEM v2 (lengths/listing + mpmem): every current package set has it
                  "--mem-build", packages_lock["builds"]["mem"], "--mpmem", tools["mpmem"],
                  # native Greedy coordinator when the bundled packages provide it
                  *(["--mpgreedy", tools["mpgreedy"]] if "mpgreedy" in tools else [])],
                 log / "04-worker", timeout=700)
    worker = json.loads(output.strip().splitlines()[-1])
    config = worker["config"]
    if (not worker["passed"] or canonical_hash(worker["installed_manifest"]) != config["runtime_fingerprint"]
            or config.get("user") != USER or config.get("linux_root") != linux_root
            or config.get("distribution") != args.distribution
            or config.get("identity") != worker["installed_manifest"].get("identity")):
        raise InstallError("Worker installation receipt is inconsistent")
    return select_worker(config, log, summary, move=move, move_back=move_back)


def select_worker(config, log, summary, *, move=None, move_back=None):
    """Remember this runtime's configuration, probe the worker and select it for this folder."""
    installed = log / "installed-config.json"
    with installed.open("xb") as stream:
        stream.write((json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    load_worker_config(installed)
    config_path = remember_worker_config(ROOT, installed)
    probe = WslJobController(ROOT, config_path=config_path)
    moved = []
    try:
        hello = probe.connect()
        catalogue = probe.catalog()
        if move is not None:
            moved = move()
            catalogue = probe.catalog()
        (log / "hello.json").write_text(json.dumps(hello, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        activate_worker_config(ROOT, config_path)
    except BaseException:
        # whatever failed after the move, the window's present runtime gets its databases back
        if moved:
            move_back(moved)
        raise
    finally:
        probe.close()
    databases = sorted(entry["db_id"] for entry in catalogue["databases"].values())
    summary.update(passed=True, runtime_id=config["runtime_id"], linux_root=config["linux_root"],
                   capabilities=hello.get("capabilities"), databases=databases, refused_databases=catalogue.get("damaged"))
    for entry in catalogue.get("damaged") or []:        # the window says it too, but only once it is opened
        say(f"    Database {entry['db_id']} is here, but this version does not use it: {entry['error']}")
    return databases


def held(entry):
    """What an update takes along from a runtime of the survey, by the names scripts/move_databases_linux.py moves them:
    its databases, MetaCleaner's host databases ("hosts/<id>") and MetaGenus's references ("references/<id>")."""
    return [*entry["databases"], *(f"{kind}/{name}" for kind in ("hosts", "references") for name in entry.get(kind) or [])]


def bare(name):
    """The name a person gave it, without the kind before it."""
    return name.rpartition("/")[2]


def say_left(left):
    """What stayed in an older runtime because a database of the same name is already in the new one."""
    for entry in left:
        say(f"    {bare(entry['name'])} of {Path(entry['from']).name} stays there: another one of the "
            "same name is used")


def database_mover(mover, sources, linux_root, log, summary):
    """(move, move_back): the finished databases of sources into linux_root (a rename
    on the same disk) and, if the new selection then fails, back where they were."""
    planned = [{"name": name, "from": entry["root"]} for entry in sources for name in held(entry)]

    def move_databases():
        try:
            output = run([*mover, *[part for entry in sources for part in ("--source", entry["root"])],
                          "--destination", linux_root], log / "05-databases", timeout=600)
            answer = json.loads(output.strip().splitlines()[-1])
            moved = answer["moved"]
        except BaseException:
            # all of them moved or none; the answer may be what was lost (Ctrl+C, a full Windows disk)
            move_back(planned)
            raise
        summary.update(moved_databases=moved, left_databases=answer.get("left") or [])
        say_left(summary["left_databases"])
        return moved

    def move_back(moved):
        failed = []
        for origin in sorted({entry["from"] for entry in moved}):
            names = [entry["name"] for entry in moved if entry["from"] == origin]
            try:
                run([*mover, "--source", linux_root, "--destination", origin, "--names", *names],
                    log / ("06-databases-back-" + Path(origin).name), timeout=600)
            except (InstallError, OSError, subprocess.SubprocessError) as error:    # the others still go back
                failed.append(f"{', '.join(names)}: {error}")
        summary["moved_back"] = moved
        if failed:
            raise InstallError(f"Databases that may have stayed in {linux_root}: " + "; ".join(failed)
                               + ". Run the update again: it finds them there")

    return move_databases, move_back


def source_runtime(runtimes, distribution):
    """The runtime whose databases an update takes (complete ones, by number): the one this folder's window uses;
    where that is empty, or the folder is new, the newest that holds databases. Not simply the newest: an update
    that stopped half-way leaves a newer one without any, and the next try then ended «Databases: none»."""
    active, own = ROOT / "wsl-worker.json", None
    if active.is_file():
        config = load_worker_config(active)
        if config["distribution"] == distribution:
            own = next((entry for entry in runtimes if entry["root"] == config["linux_root"]), None)
    if own is not None and any(held(entry) for entry in runtimes if entry["number"] >= own["number"]):
        return own
    return next((entry for entry in reversed(runtimes) if held(entry)), own or runtimes[-1])


def update(args, wsl, log, summary):
    """--update: a new runtime in the existing system; databases move into it."""
    say("2/4 Checking the MetaPool system, its windows and jobs…")
    packages_lock = json.loads((LINUX / "linux-packages-lock.json").read_text(encoding="utf-8"))
    user = [wsl.executable, "--distribution", args.distribution, "--user", USER, "--exec"]
    # rstrip of the line's end only: a folder whose name ends in a space (an ideographic one, say) is another
    # folder, and strip() would name its neighbour.
    mount = run([*user, "/usr/bin/wslpath", "-a", "-u", str(ROOT)], log / "01-mount", timeout=120).rstrip("\r\n")
    if not mount.startswith("/mnt/") or "\n" in mount:
        raise InstallError("Unexpected Windows folder mapping in WSL: " + mount)
    home = "/home/" + USER
    mover = [*user, "/usr/bin/python3", "-B", mount + "/scripts/move_databases_linux.py"]
    found = json.loads(run([*mover, "--survey", home], log / "02-runtimes", timeout=120).strip().splitlines()[-1])
    summary["survey"] = found
    if found["running_workers"]:
        raise InstallError("A MetaPool window is still connected to this system; close every MetaPool window, "
                           "then run the update again.")
    if found.get("running_builds"):
        raise build_running(found)
    runtimes = [entry for entry in found["runtimes"] if entry["complete"]]
    if not runtimes:
        raise InstallError("No MetaPool runtime in this system; run the installer without --update")
    current = source_runtime(runtimes, args.distribution)
    holding = [entry for entry in found["runtimes"] if held(entry)]
    # the current one first: where two have a database of the same name, its own is the one that moves
    sources = [entry for entry in holding if entry["number"] >= current["number"]]
    older = [entry for entry in reversed(holding) if entry["number"] < current["number"]]
    if older:
        say("    Older MetaPool runtimes hold databases too: " + "; ".join(
            f"{Path(entry['root']).name}: {', '.join(map(bare, held(entry)))}" for entry in older))
        if answered_yes("Type YES to move them to the new version as well (Enter: they stay where they are): "):
            sources += older
    summary["databases_from"] = [entry["root"] for entry in sources]
    number = max(entry["number"] for entry in found["runtimes"]) + 1
    linux_root = f"{home}/metapool-wsl-runtime-v{number}"
    confirm_unfinished([entry for entry in found["runtimes"] if entry in sources or entry is current],
                       args.accept_unfinished, summary)

    say("3/4 Adding the Linux packages of this release…")
    summary["linux_packages"] = json.loads(run(
        [*user, "/usr/bin/python3", "-B", mount + "/scripts/install_new_pc_linux.py", "--add-missing",
         "--distribution", args.distribution, "--user", USER, "--packages", mount + "/linux"],
        log / "03-packages", timeout=600).strip().splitlines()[-1])

    move_databases, move_back = database_mover(mover, sources, linux_root, log, summary)
    say("4/4 Installing the new worker and moving the databases…")
    databases = install_worker(args, wsl, log, summary, mount, packages_lock, linux_root,
                               move=move_databases if sources else None, move_back=move_back)
    say("Done. Databases: " + (", ".join(databases) or "none") + ". Open MetaPool.exe.")
    return 0


def linux_survey(args, wsl, log, name):
    """(mount of this folder in WSL, runtimes survey) of the metapool account."""
    user = [wsl.executable, "--distribution", args.distribution, "--user", USER, "--exec"]
    mount = run([*user, "/usr/bin/wslpath", "-a", "-u", str(ROOT)], log / (name + "-mount"), timeout=120).rstrip("\r\n")
    if not mount.startswith("/mnt/") or "\n" in mount:
        raise InstallError("Unexpected Windows folder mapping in WSL: " + mount)
    found = json.loads(run([*user, "/usr/bin/python3", "-B", mount + "/scripts/move_databases_linux.py",
                            "--survey", "/home/" + USER], log / (name + "-survey"), timeout=120).strip().splitlines()[-1])
    return mount, found


def memory_note(args, wsl, log, summary):
    """WSL gets half of the RAM unless %USERPROFILE%\\.wslconfig says otherwise: say so.

    Said after a fresh install, --update and --attach. It comes after the work is done, so a memory that cannot be
    read is said and does not fail the run."""
    class Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong), ("total", ctypes.c_ulonglong),
                    ("available", ctypes.c_ulonglong), ("page_total", ctypes.c_ulonglong),
                    ("page_available", ctypes.c_ulonglong), ("virtual_total", ctypes.c_ulonglong),
                    ("virtual_available", ctypes.c_ulonglong), ("extended", ctypes.c_ulonglong)]
    try:
        status = Status(length=ctypes.sizeof(Status))
        windows = status.total if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)) else 0
        line = run([wsl.executable, "--distribution", args.distribution, "--user", USER, "--exec", "/usr/bin/head",
                    "-1", "/proc/meminfo"], log / "memory", timeout=60)
        linux = int(line.split()[1]) * 1024
    except (InstallError, OSError, subprocess.SubprocessError, ValueError, IndexError, AttributeError) as error:
        summary["memory"] = {"error": f"{type(error).__name__}: {error}"}
        say("    Memory: could not be read (" + str(error)[:200] + "); the installation itself is done.")
        return
    advice = memory_advice(windows, linux)
    summary["memory"] = {"windows_bytes": windows, "wsl_bytes": linux, "advice": advice["kind"]}
    for text in advice["lines"]:
        say(text)


def memory_advice(windows: int, linux: int) -> dict:
    """What to say about the memory of MetaPool's Linux (WSL) beside Windows: {"kind", "lines"}.

    Too little for Linux (below 75 % of the PC's): the .wslconfig line that gives it more. Too
    much (memory=256GB on a PC of 256 GB leaves Windows ~4 GB):
    when Windows is left less than 16 GiB or 15 % of the RAM, whichever is smaller, the same line
    with the same 86 % — so a small PC with WSL's default half is not warned."""
    gib = 1024 ** 3
    lines = [f"    Memory: this PC {windows / gib:.0f} GiB, MetaPool's Linux sees {linux / gib:.0f} GiB"]
    if not windows:
        return {"kind": "unknown", "lines": lines}
    give = int(windows / gib * 0.86)
    write = (f"in %USERPROFILE%\\.wslconfig write\n      [wsl2]\n      memory={give}GB\n"
             "    then `wsl --shutdown` and open MetaPool again.")
    if linux < 0.75 * windows:
        return {"kind": "more", "lines": lines + ["    To give it more (one nr_euk part needs ~112 GiB): " + write]}
    left = windows - linux
    if left < min(16 * gib, 0.15 * windows):
        return {"kind": "less", "lines": lines + [
            f"    Windows keeps only ~{max(left, 0) / gib:.0f} GiB beside it: during a long build or analysis Windows "
            "may run out of memory and stop Linux with it. Leave Windows more: " + write]}
    return {"kind": "ok", "lines": lines}


def add_access(args, vhdx, log, summary):
    """The disk was made on another PC under another Windows user: WSL leaves its ext4.vhdx to that user
    and the Administrators group, so WSL of this user is refused the file. Offer to add this user to the file's
    access list, as administrator: one entry more, with the full access WSL gave the first user. The first PC's
    user keeps its access; the owner and the data do not change."""
    name, sid = disk.current_user()
    argv = disk.grant_command(vhdx, sid)
    command = disk.powershell_command(argv)  # pasted into PowerShell, every argument literal
    summary["disk_access"] = {"refused_for": name, "sid": sid, "command": argv}
    say(f"    Windows does not let this user ({name}) open the disk: it was made on another PC under another "
        "Windows user, and WSL leaves the disk file to that user and the Administrators group.")
    say(f"    MetaPool can add {name} to the file's access list, with the same full access the first user has. "
        "Windows asks for administrator rights. The first PC's user keeps its access; the owner and the data do "
        "not change.")
    if not args.yes:
        try:
            answer = input("Type YES to add the access: ")
        except EOFError:  # no console to answer in: the same as "no"
            answer = ""
        if answer.strip() != "YES":
            raise InstallError("Stopped; the disk and this PC's WSL are unchanged. Run again and type YES, or let "
                               "an administrator run in PowerShell: " + command)
    say("    Windows asks for administrator rights now: its window names icacls (Microsoft Windows), the program "
        "that adds the access. Answer Yes.")
    try:
        code = disk.run_elevated(argv[0], argv[1:])
    except PermissionError:
        raise InstallError("Windows did not give administrator rights (its window was declined or closed); the "
                           "disk is unchanged. Run again and answer Yes, or let an administrator run in PowerShell: "
                           + command) from None
    except OSError as error:  # TimeoutError too
        raise InstallError(f"The access could not be added ({error}). An administrator can run in PowerShell: " + command) from None
    summary["disk_access"]["exit_code"] = code
    (log / "02-add-access.json").write_text(json.dumps({"argv": argv, "as_administrator": True, "exit_code": code},
                                                       ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if code != 0 or disk.can_open(vhdx) is False:
        raise InstallError(f"The access was not added (icacls exit {code}). An administrator can run in PowerShell: " + command)
    summary["disk_access"]["added"] = True
    say(f"    Access added for {name}.")


def attach(args, wsl, log, summary):
    """--attach: the Linux disk of MetaPool brought from another PC; one made under another Windows
    user first gets this user in its access list, after a YES."""
    if disk.elevated_by_uac():
        # «as administrator» the disk file may open through the Administrators group alone, and the check below
        # would pass; MetaPool's window runs without those rights and would then be refused the disk
        raise InstallError("Attach-MetaPool-Disk.cmd was started «as administrator». Start it by double-clicking "
                           "it: the disk must open for this user without administrator rights, as MetaPool's window "
                           "opens it. When rights are needed, the installer asks Windows for them itself. Nothing "
                           "was changed.")
    say("2/4 Finding the MetaPool Linux disk…")
    vhdx = disk.find_disk(ROOT, args.attach or None)
    summary["disk"] = str(vhdx)
    say("    " + str(vhdx))
    access = disk.can_open(vhdx)
    summary["disk_open"] = {True: "yes", False: "refused", None: "in use"}[access]
    if access is False:
        add_access(args, vhdx, log, summary)
    systems = disk.registered_systems()
    known = disk.system_of_disk(vhdx, systems)
    if known is not None:
        say(f"    Already registered on this PC as {known}")
        args.distribution = known
    else:
        if args.distribution in wsl.distributions or args.distribution in systems:
            base = systems.get(args.distribution)
            if base is not None and not base.exists() and args.replace_missing:
                # its disk folder is gone (another drive letter): nothing on disk can be deleted
                say(f"    {args.distribution} pointed to {base}, which no longer exists: its registration is removed")
                # looked at again at the last moment: --unregister deletes the disk the name points to
                if Path(base).exists() or disk.registered_systems().get(args.distribution) != base:
                    raise InstallError("The registered disk folder appeared again, or the name points to another disk "
                                       "now; nothing was changed")
                run([wsl.executable, "--unregister", args.distribution], log / "01-forget-missing", timeout=120)
            else:
                missing = base is not None and not base.exists()
                raise InstallError(
                    f"This PC already has a WSL system named {args.distribution} ({base or 'disk unknown'}). "
                    + ("Its disk folder no longer exists (another drive letter?): run again with --replace-missing "
                       "to register this disk under that name instead. "
                       if missing else
                       "Attach this disk under another name: --attach --distribution MetaPool-SSD (MetaPool then "
                       "installs this folder's version for that name; the databases move to it, nothing is copied)."))
        say(f"3/4 Registering it as {args.distribution} (nothing is copied)…")
        run([wsl.executable, "--import-in-place", args.distribution, str(vhdx)], log / "02-import-in-place",
            timeout=600)
    ready = probe_wsl(selected_distribution=args.distribution, timeout=60)
    if not ready.ready:
        raise InstallError("The attached system does not start: " + str(ready.reason))
    summary["distribution"] = args.distribution
    mount, found = linux_survey(args, wsl, log, "03")
    summary["survey"] = found
    complete = [entry for entry in found["runtimes"] if entry["complete"]]
    if not complete:
        raise InstallError("This disk holds no MetaPool runtime; nothing was changed in it")
    user = [wsl.executable, "--distribution", args.distribution, "--user", USER, "--exec"]
    say("4/4 Choosing the MetaPool runtime on the disk…")
    for entry in reversed(complete):
        manifest_path = entry["root"] + "/worker-manifest.json"
        manifest = json.loads(run([*user, "/usr/bin/cat", manifest_path], log / f"04-manifest-v{entry['number']}",
                                  timeout=60))
        if manifest.get("distribution") != args.distribution or not disk.same_source(manifest, ROOT):
            continue
        digest = run([*user, "/usr/bin/sha256sum", manifest_path], log / f"04-sha-v{entry['number']}",
                     timeout=60).split()[0]
        # databases another runtime holds (the disk used under another WSL name or
        # version elsewhere) move into this one, as --update does: a rename
        # (MetaCleaner's host databases too, and MetaGenus's references); the newest runtime's come first
        sources = [other for other in reversed(found["runtimes"]) if other["root"] != entry["root"] and held(other)]
        move = move_back = None
        if sources:
            if found["running_workers"] or found.get("running_builds"):
                raise InstallError("Databases of another MetaPool runtime on this disk would move to this one, but "
                                   "a MetaPool window or a database build is running; close or finish it first. "
                                   "Nothing was changed.")
            names = ", ".join(bare(name) for other in sources for name in held(other))
            say("    Databases of another runtime on this disk move to this one: " + names)
            confirm_unfinished(sources, args.accept_unfinished, summary)
            mover = [*user, "/usr/bin/python3", "-B", mount + "/scripts/move_databases_linux.py"]
            move, move_back = database_mover(mover, sources, entry["root"], log, summary)
        databases = select_worker(disk.config_from_manifest(manifest, digest, entry["root"]), log, summary,
                                  move=move, move_back=move_back)
        summary["reused_runtime"] = entry["root"]
        memory_note(args, wsl, log, summary)
        say("Done. Databases: " + (", ".join(databases) or "none") + ". Open MetaPool.exe. Before unplugging the "
            "disk: Install-MetaPool.cmd --detach.")
        return 0
    # another MetaPool version (or another WSL name) on the disk: this folder's runtime, as --update
    say("    The disk has another MetaPool version (or was installed under another name): this folder's version "
        "is installed next to it and the databases move to it")
    if not args.yes:
        try:
            answer = input("Type YES to install it on the disk: ")
        except EOFError:  # no console to answer in: the same as "no"
            answer = ""
        if answer.strip() != "YES":
            raise InstallError("Stopped; the disk stays registered and unchanged. Open the MetaPool folder of the "
                               "disk's version, or run again and type YES.")
    code = update(args, wsl, log, summary)
    memory_note(args, wsl, log, summary)
    return code


def wait_released(vhdx, seconds):
    deadline = time.monotonic() + seconds
    while not disk.released(vhdx):
        if time.monotonic() > deadline:
            return False
        time.sleep(2)
    return True


def detach(args, wsl, log, summary):
    """--detach: stop MetaPool's Linux and check that Windows released its disk."""
    name = args.distribution
    say(f"2/3 Stopping {name}…")
    if name not in wsl.distributions:
        raise InstallError(f"No WSL system {name} on this PC")
    base = disk.registered_systems().get(name)
    if base is None:
        raise InstallError(f"The disk of {name} is not known to this PC's WSL registration")
    vhdx = Path(base) / disk.VHDX
    summary["disk"] = str(vhdx)
    _, found = linux_survey(args, wsl, log, "01")
    if found["running_workers"]:
        raise InstallError("A MetaPool window is still connected; close every MetaPool window (and the command "
                           "line), then run --detach again.")
    if found.get("running_builds"):
        raise build_running(found)
    unfinished = [run_["run_id"] for entry in found["runtimes"] for run_ in entry["unfinished_runs"]]
    if unfinished:
        say("    Jobs not completed stay on the disk: " + ", ".join(unfinished))
    run([wsl.executable, "--terminate", name], log / "02-terminate", timeout=120)
    say("3/3 Waiting until Windows releases the disk…")
    if not wait_released(vhdx, 15):
        # WSL keeps every disk of its one Linux machine until that machine stops
        try:
            others = [line.strip() for line in run([wsl.executable, "--list", "--running", "--quiet"],
                                                   log / "03-running", timeout=60).splitlines() if line.strip()]
        except InstallError:
            others = []
        summary["other_running_systems"] = others
        say("    Windows keeps the disk while WSL runs" + (" (running: " + ", ".join(others) + ")" if others else "")
            + ". It is released when every WSL system on this PC stops (`wsl --shutdown`).")
        if not args.yes:
            try:
                answer = input("Type YES to stop every WSL system now: ")
            except EOFError:
                answer = ""
            if answer.strip() != "YES":
                raise InstallError("Not stopped: the disk is still in use, do not unplug it. Run --detach again "
                                   "when the other Linux work can stop.")
        run([wsl.executable, "--shutdown"], log / "04-shutdown", timeout=180)
        summary["wsl_shutdown"] = True
        if not wait_released(vhdx, 60):
            raise InstallError(
                "Windows still holds the disk after `wsl --shutdown`: close programs that use the file, then run "
                "--detach again. Never run `wsl --unregister " + name + "`: it deletes the disk with every "
                "database.")
    summary["passed"] = True
    say(f"Done: the disk is free; remove it safely (Safely Remove Hardware). {name} stays registered on this PC: "
        f"plug the disk in with the same letter and open MetaPool.exe, or run --attach. Never run "
        f"`wsl --unregister {name}`: it deletes the disk with every database.")
    return 0


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--distribution", default=None,
                     help="WSL name of the new distribution (a different name only for a rehearsal)")
    cli.add_argument("--location", type=Path,
                     help="Folder for the new distribution disk on a large drive, e.g. E:\\MetaPool\\wsl "
                          "(required when the default %%LOCALAPPDATA%%\\MetaPool\\wsl\\<name> is on the system drive)")
    cli.add_argument("--update", action="store_true",
                     help="Update an existing MetaPool system; its databases move to the new runtime")
    cli.add_argument("--accept-unfinished", action="store_true",
                     help="--update without asking although some jobs are not completed (they cannot be resumed)")
    cli.add_argument("--attach", nargs="?", const="", metavar="EXT4.VHDX",
                     help="Use the MetaPool Linux disk brought from another PC (default: the one in "
                          "<this drive>\\MetaPool\\wsl); registered where it lies, nothing is copied")
    cli.add_argument("--replace-missing", action="store_true",
                     help="--attach: the WSL name is registered to a disk folder that no longer exists "
                          "(another drive letter): register this disk under that name instead")
    cli.add_argument("--yes", action="store_true",
                     help="--attach: install this folder's version on the disk without asking when it has another, "
                          "and add this PC's user to the access list of a disk made under another Windows user "
                          "(Windows still asks for administrator rights); "
                          "--detach: stop every WSL system without asking when Windows keeps the disk")
    cli.add_argument("--detach", action="store_true",
                     help="Stop MetaPool's Linux and check that Windows released its disk, before unplugging it")
    args = cli.parse_args()
    if sum((args.update, args.attach is not None, args.detach)) > 1:
        cli.error("choose one of --update, --attach, --detach")
    validate_linux_user(USER)
    if os.name != "nt":
        raise InstallError("Run this installer on Windows")
    log = new_log_folder(ROOT / "work")
    summary = {"distribution": args.distribution, "user": USER, "passed": False, "steps": []}
    try:
        if args.distribution is None:
            # the system this folder's window uses (--update too: a disk attached under another name)
            active = ROOT / "wsl-worker.json"
            args.distribution = (load_worker_config(active)["distribution"]
                                 if (args.detach or args.update) and active.is_file() else DISTRIBUTION)
            summary["distribution"] = args.distribution
        held = only_installer()  # noqa: F841 - until this process ends
        # an update and an attached disk said «1/5» and then went on with «2/4»
        say(f"1/{3 if args.detach else 4 if args.update or args.attach is not None else 5} Checking WSL…")
        wsl = probe_wsl(timeout=60)     # a busy or just started PC took longer than 15 s: «not installed»
        if not wsl.installed:
            if wsl.executable is not None and any(command.timed_out for command in wsl.commands):
                raise InstallError("WSL did not answer within a minute. Wait until the PC is less busy, or restart "
                                   "Windows, then run this again. Nothing was changed.")
            raise InstallError("WSL is not installed. Open PowerShell as administrator, run "
                               "`wsl --install --no-distribution`, restart Windows, then start this installer again.")
        if args.attach is not None:
            return attach(args, wsl, log, summary)
        if args.detach:
            return detach(args, wsl, log, summary)
        if args.update:
            if args.distribution not in wsl.distributions:
                raise InstallError(f"WSL distribution {args.distribution} is not on this PC; run the installer "
                                   "without --update.")
            code = update(args, wsl, log, summary)
            if code == 0:
                memory_note(args, wsl, log, summary)
            return code
        if args.distribution in wsl.distributions:
            raise InstallError(
                f"WSL distribution {args.distribution} already exists; it is kept as is. If it is a working MetaPool "
                "system, run Install-MetaPool.cmd --update. If an earlier installation was interrupted, remove that "
                f"unfinished system with `wsl --unregister {args.distribution}` (this deletes everything inside it) "
                "and its folder, then run the installer again.")
        if args.location is None:
            default = Path(os.environ["LOCALAPPDATA"]) / "MetaPool" / "wsl" / args.distribution
            if default.drive.upper() == os.environ.get("SystemDrive", "C:").upper():
                # The Linux disk holds every database (nr_euk: ~335 GB) and never shrinks.
                raise InstallError(
                    "Choose where the MetaPool Linux disk goes: it holds every database (hundreds of GB) and must not "
                    "fill the system drive by default. Example: Install-MetaPool.cmd --location E:\\MetaPool\\wsl "
                    "(a folder on a large disk; pass a folder on C: explicitly to use C: anyway).")
        location = (args.location or default).resolve()
        if location.exists():
            raise InstallError("Folder for the new distribution already exists; it is kept: " + str(location)
                               + " (choose another --location)")
        say("    Linux disk: " + str(location))
        summary["steps"].append("wsl present")

        say("2/5 Checking the bundled Ubuntu image and packages…")
        image_lock = json.loads((LINUX / "ubuntu-lock.json").read_text(encoding="utf-8"))
        image = LINUX / image_lock["file"]
        if image.stat().st_size != image_lock["size_bytes"] or sha256(image) != image_lock["sha256"]:
            raise InstallError("Ubuntu image differs from its pin; extract the complete MetaPool folder again")
        packages_lock = json.loads((LINUX / "linux-packages-lock.json").read_text(encoding="utf-8"))
        if sha256(LINUX / packages_lock["archive"]) != packages_lock["archive_sha256"]:
            raise InstallError("Linux package archive differs from its pin; extract the complete folder again")
        location.parent.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(location.parent).free
        if free < 8 * 1024 ** 3:
            raise InstallError(f"At least 8 GiB free space is needed on {location.anchor} (free: {free / 1024 ** 3:.1f} GiB)")
        summary["steps"].append("image and packages verified")

        say("3/5 Creating the MetaPool Linux system (1–3 min)…")
        run([wsl.executable, "--import", args.distribution, str(location), str(image), "--version", "2"],
            log / "01-import", timeout=1800)
        ready = probe_wsl(selected_distribution=args.distribution, timeout=60)
        if not ready.ready:
            raise InstallError("The new distribution does not start")
        summary["steps"].append("distribution imported")
        root = [wsl.executable, "--distribution", args.distribution, "--user", "root", "--exec"]
        mount = run([*root, "/usr/bin/wslpath", "-a", "-u", str(ROOT)], log / "02-mount", timeout=60).rstrip("\r\n")
        if not mount.startswith("/mnt/") or "\n" in mount:
            raise InstallError("Unexpected Windows folder mapping in WSL: " + mount)

        say("4/5 Creating the metapool account and Kaiju packages…")
        receipt = json.loads(run([*root, "/usr/bin/python3", "-B", mount + "/scripts/install_new_pc_linux.py",
                                  "--distribution", args.distribution, "--user", USER, "--packages", mount + "/linux"],
                                 log / "03-account-and-packages", timeout=600).strip().splitlines()[-1])
        home = "/home/" + USER
        summary["steps"].append("account and packages")
        summary["linux_packages"] = receipt

        say("5/5 Installing the MetaPool worker and checking it…")
        linux_root = home + "/metapool-wsl-runtime-v1"
        install_worker(args, wsl, log, summary, mount, packages_lock, linux_root)
        summary.update(location=str(location))
        memory_note(args, wsl, log, summary)
        say("Done. Open MetaPool.exe; in the window choose “Install tiny example” to try it.")
    except Exception as error:
        summary["error"] = f"{type(error).__name__}: {error}"
        print("\nINSTALLATION STOPPED:\n  " + str(error), flush=True)
        print("  Logs: " + str(log), flush=True)
        return 1
    finally:
        (log / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
