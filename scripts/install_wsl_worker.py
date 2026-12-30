"""Install a new immutable worker source bundle inside native Linux storage.

Invoked explicitly in the named WSL distribution. Existing runtimes, engines,
databases and job checkpoints are never overwritten.
"""
import argparse
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import signal
import subprocess
import sys
import uuid

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE / "src"))
from metapool.engines.kaiju.adapter import GREEDY_FRONTIER_BUILDS, MEM_V2_BUILDS, greedy_frontier_patchset, mem_patchset
from metapool.engines.kaiju.registry import EngineRegistry, sha256_file
from metapool import kaiju_pins
from metapool.platform import native
from metapool.runtime.wsl_worker import (canonical_hash, linux_identity,
    reject_path_symlinks, validate_linux_user, validate_runtime_location)
from metapool.runtime.store import atomic_json
from metapool.results.kaiju_outputs import PinnedPackage
sys.path.insert(0, str(Path(__file__).resolve().parent))  # -P, -I and PYTHONSAFEPATH (launch-python) leave it out
from bundle_linux_python import bundle_python, copy_bundle

BUILDS = {"upstream": kaiju_pins.UPSTREAM_BUILD,
          "mem": MEM_V2_BUILDS[0],
          "greedy": kaiju_pins.GREEDY_FRONTIER_BUILD}


def checked(argv, **kwargs):
    """subprocess.run(check=True) whose error carries the child's own message."""
    result = subprocess.run(argv, capture_output=True, text=True, **kwargs)
    if result.returncode:
        message = (result.stderr.strip() or result.stdout.strip())[-2000:]
        raise RuntimeError(f"{Path(argv[0]).name} exited {result.returncode}: {message}")
    return result


def installation_identity(requested_user):
    validate_linux_user(requested_user)
    identity = linux_identity()
    if identity["username"] != requested_user:
        raise ValueError("Installer was not started as the explicitly requested Linux user")
    return identity


def installation_destination(value, identity):
    target = validate_runtime_location(value, identity)
    reject_path_symlinks(target)
    home = target.parent
    if not home.is_dir() or home.stat().st_uid != identity["uid"]:
        raise ValueError("Selected Linux home must exist and belong to the requested account")
    if not os.access(home, os.W_OK | os.X_OK):
        raise PermissionError("Requested Linux user cannot create its worker directory")
    if target.exists():
        raise FileExistsError("Existing runtime cannot be replaced: " + str(target))
    return target


def installation_engines(value, identity):
    posix = PurePosixPath(value)
    if (not posix.is_absolute() or posix.as_posix() != value or ".." in posix.parts
            or any(char in value for char in "\0\r\n")):
        raise ValueError("Engines require a canonical absolute Linux directory")
    if identity["uid"] != 0 and not posix.is_relative_to(PurePosixPath(identity["home"])):
        raise ValueError("Non-root engine packages must be inside the selected Linux home")
    path = Path(value)
    reject_path_symlinks(path)
    if not path.is_dir():
        raise FileNotFoundError("Selected engine package directory does not exist")
    for entry in path.rglob("*"):
        reject_path_symlinks(entry)
    return path


def install(argv=None) -> dict:
    """Install a new runtime; its receipt: {"passed", "config", "installed_manifest"}."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", required=True)
    parser.add_argument("--engines-root", required=True)
    parser.add_argument("--distribution", required=True)
    parser.add_argument("--user", required=True, help="Explicit normal Linux username, or root for a legacy development installation")
    parser.add_argument("--helpers", help="Pinned Kaiju helper package (kaiju2table, addTaxonNames, kaiju2krona)")
    parser.add_argument("--krona", help="Pinned KronaTools package; needs --helpers")
    parser.add_argument("--greedy-build", choices=GREEDY_FRONTIER_BUILDS, default=BUILDS["greedy"],
                        help="Pinned Greedy frontier build (v7, v6, v5 with the index copied into memory, v4 without the "
                             "read-ahead, or v3 with one thread per part)")
    parser.add_argument("--mpmem", required=True, help="Pinned MEM v2 coordinator package (MEM over parts)")
    parser.add_argument("--mem-build", choices=MEM_V2_BUILDS, default=BUILDS["mem"],
                        help="MEM v2 lengths/listing build (v4 and v3 read the index in place)")
    parser.add_argument("--mpgreedy", help="Pinned native Greedy coordinator package (needs a frontier v3 to v7 build)")
    parser.add_argument("--python-bundle", help="The Python the Linux release carries, for a computer's own Linux "
                                                 "(--distribution 'this Linux'); else this system's Python is copied")
    args = parser.parse_args(argv)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    if args.mpgreedy and args.greedy_build not in GREEDY_FRONTIER_BUILDS:
        parser.error("--mpgreedy needs a frontier v3 to v7 Greedy build: " + ", ".join(GREEDY_FRONTIER_BUILDS))
    if args.krona and not args.helpers:
        parser.error("--krona needs --helpers")
    if native.is_native(args.distribution):
        if sys.platform != "linux" or not args.python_bundle:
            parser.error("'this Linux' needs a Linux system and --python-bundle")
        identity = native.account(PurePosixPath(args.destination).parent.as_posix())
        if identity["username"] != args.user:
            raise ValueError("Installer was not started as the explicitly requested Linux user")
    elif sys.platform != "linux" or os.environ.get("WSL_DISTRO_NAME") != args.distribution:
        raise RuntimeError("Install inside the explicitly selected WSL distribution")
    else:
        identity = installation_identity(args.user)
    target = installation_destination(args.destination, identity)
    registry = EngineRegistry(installation_engines(args.engines_root, identity))
    builds = dict(BUILDS, greedy=args.greedy_build, mem=args.mem_build)
    pins = {}
    for kind, build_id in builds.items():
        pin = registry.pin(build_id)
        if pin.platform != "linux" or pin.upstream_commit != kaiju_pins.COMMIT:
            raise ValueError("Worker installation requires the audited native Linux engine packages")
        expected = {"upstream": None,
                    "mem": mem_patchset(pin),
                    "greedy": greedy_frontier_patchset(pin)}[kind]
        if kind == "greedy" and pin.patchset != expected:
            raise ValueError("The Greedy build must carry a frontier patchset")
        if pin.patchset != expected:
            raise ValueError("A required patchset cannot be replaced by another package")
        pin.verify()
        pins[build_id] = {"manifest_sha256": pin.manifest_hash, "artifacts": dict(pin.hashes)}
    postprocess = None
    if args.helpers:
        # Post-processing packages are pinned like engines: the manifest hash
        # here, every file re-hashed by the worker before each use.
        postprocess = {}
        for key, value, manifest_name, kind in (("helpers", args.helpers, "tools.json", "kaiju-helper-tools"),
                                                ("krona", args.krona, "krona.json", "krona-tools")):
            if not value:
                continue
            root = installation_engines(value, identity)
            package = PinnedPackage(root, manifest_name, sha256_file(root / manifest_name), kind)
            package.verify()
            postprocess[key] = {"root": str(root), "manifest_sha256": package.manifest_sha256}
    mem_v2 = None
    if args.mpmem:
        root = installation_engines(args.mpmem, identity)
        package = PinnedPackage(root, "tools.json", sha256_file(root / "tools.json"), "metapool-native-tools")
        tool_manifest = package.verify()
        if tool_manifest.get("protocol") != "metapool-mem-v2-coordinator-1":
            raise ValueError("The MEM v2 coordinator package has another protocol")
        mem_v2 = {"mpmem": {"root": str(root), "manifest_sha256": package.manifest_sha256}}
    greedy_native = None
    if args.mpgreedy:
        root = installation_engines(args.mpgreedy, identity)
        package = PinnedPackage(root, "tools.json", sha256_file(root / "tools.json"), "metapool-native-tools")
        tool_manifest = package.verify()
        if tool_manifest.get("protocol") != "metapool-greedy-coordinator-1":
            raise ValueError("The Greedy coordinator package has another protocol")
        greedy_native = {"mpgreedy": {"root": str(root), "manifest_sha256": package.manifest_sha256}}
    if not (SOURCE / "tests" / "fixtures" / "tiny").is_dir():
        raise FileNotFoundError("tests/fixtures/tiny is missing; extract the complete MetaPool folder again")
    target.mkdir()
    try:
        inventory = {}
        def copy(path, relative):
            reject_path_symlinks(path)
            output = target / relative
            output.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, output)
            inventory[relative] = sha256_file(output)
            if inventory[relative] != sha256_file(path):
                raise ValueError("Source changed during worker installation")
        for path in sorted((SOURCE / "src").rglob("*.py")):
            copy(path, path.relative_to(SOURCE).as_posix())
        fixture = SOURCE / "tests" / "fixtures" / "tiny"
        for path in sorted(fixture.rglob("*")):
            if path.is_file() and path.suffix not in {".fmi", ".bwt", ".sa", ".pyc"}:
                copy(path, "fixtures/tiny/" + path.relative_to(fixture).as_posix())
        python_runtime = (copy_bundle(args.python_bundle, target / "runtime" / "python") if args.python_bundle
                          else bundle_python(target / "runtime" / "python"))
        inventory.update({"runtime/python/" + key: value
                          for key, value in python_runtime["files_sha256"].items()})
        environment = dict(os.environ, PYTHONPATH=str(target / "src"))
        fingerprint = checked(
            [python_runtime["python_launch_path"], "-c",
             "import json; from metapool.runtime.wsl_worker import system_fingerprint; print(json.dumps(system_fingerprint()))"],
            env=environment, timeout=20)
        manifest = {"schema_version": 1, "protocol_version": 1,
                    "runtime_id": "metapool-wsl-" + uuid.uuid4().hex,
                    "distribution": args.distribution, "system": json.loads(fingerprint.stdout),
                    "identity": identity,
                    "python_runtime": {key: value for key, value in python_runtime.items()
                                       if key != "files_sha256"},
                    "engines_root": str(registry.root), "engine_builds": builds,
                    "engine_pins": pins, "files_sha256": inventory,
                    "windows_project_mount": str(SOURCE), "large_database_tested": False}
        if postprocess is not None:
            manifest["postprocess"] = postprocess
        if mem_v2 is not None:
            manifest["mem_v2"] = mem_v2
        if greedy_native is not None:
            manifest["greedy_native"] = greedy_native
        atomic_json(target / "worker-manifest.json", manifest)
        manifest_hash = sha256_file(target / "worker-manifest.json")
        checked(
            [python_runtime["python_launch_path"], "-c",
             "import sys; from metapool.runtime.wsl_worker import RuntimePin; RuntimePin(sys.argv[1],sys.argv[2]).verify()",
             str(target), manifest_hash],
            env=environment, timeout=30)
        config = {"schema_version": 1, "distribution": args.distribution, "user": identity["username"],
                  "identity": identity,
                  "linux_root": str(target), "python": python_runtime["python_launch_path"],
                  "worker_module": "metapool.runtime.wsl_worker",
                  "runtime_id": manifest["runtime_id"], "runtime_fingerprint": canonical_hash(manifest),
                  "worker_manifest_sha256": manifest_hash}
    except BaseException:
        # A runtime that did not finish is removed: a later --update must never
        # take a half-installed folder for a MetaPool runtime.
        shutil.rmtree(target, ignore_errors=True)
        raise
    # The host publishes this configuration only after checking the receipt.
    return {"passed": True, "config": config, "installed_manifest": manifest}


def main():
    print(json.dumps(install(), ensure_ascii=True))


if __name__ == "__main__":
    main()
