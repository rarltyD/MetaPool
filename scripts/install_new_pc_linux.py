"""Root step of a new-PC installation inside the freshly imported MetaPool distro.

Creates the ordinary MetaPool account and unpacks the pinned offline Linux
packages into its storage. Every package is checked against the lock before it
is published. Nothing that already exists is replaced: an existing account
home, engine store or tool store stops the installation.

--add-missing (for `Install-MetaPool.cmd --update`, run as the MetaPool account):
packages of this release that the store lacks are added; a package already in
the store must equal the release's pin exactly. Package paths carry versions,
so an existing one is never replaced.
"""
import argparse
import json
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import sys
import tarfile
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from metapool.engines.kaiju.registry import EngineRegistry, sha256_file
from metapool.results.kaiju_outputs import PinnedPackage
from metapool.runtime.wsl_worker import validate_linux_user

PERL = "/usr/bin/perl"      # runs KronaTools
OS_TOOLS = ("/usr/bin/python3", PERL, "/usr/sbin/useradd", "/bin/bash")


def verify_packages(lock, store):
    """Every engine and tool of the lock, as found under store, equals its pin."""
    registry = EngineRegistry(store / "engines/kaiju")
    for build, manifest_hash in lock["engines"].items():
        pin = registry.pin(build)
        pin.verify()
        if pin.manifest_hash != manifest_hash:
            raise ValueError("Engine differs from the lock: " + build)
    for spec in lock["tools"].values():
        PinnedPackage(store / spec["path"], spec["manifest"], spec["manifest_sha256"], spec["kind"]).verify()


def package_paths(lock):
    return ["engines/kaiju/" + build for build in lock["engines"]] + [spec["path"] for spec in lock["tools"].values()]


def unpack(archive, staging):
    staging.mkdir(parents=True)
    with tarfile.open(archive) as tar:
        tar.extractall(staging, filter="data")


def add_missing(lock, archive, store):
    """Add the release's packages the store lacks; existing ones must match the lock."""
    present = [relative for relative in package_paths(lock) if (store / relative).exists()]
    missing = [relative for relative in package_paths(lock) if relative not in present]
    for spec in lock["tools"].values():
        if spec["path"] in present:
            PinnedPackage(store / spec["path"], spec["manifest"], spec["manifest_sha256"], spec["kind"]).verify()
    registry = EngineRegistry(store / "engines/kaiju")
    for build, manifest_hash in lock["engines"].items():
        if "engines/kaiju/" + build in present:
            pin = registry.pin(build)
            pin.verify()
            if pin.manifest_hash != manifest_hash:
                raise ValueError("Installed engine " + build + " differs from this release's pin; it is kept")
    if missing:
        staging = store.parent / f".metapool-update-staging-{uuid.uuid4().hex}"
        try:
            unpack(archive, staging)
            verify_packages(lock, staging)
            for relative in missing:
                (store / relative).parent.mkdir(parents=True, exist_ok=True)
                os.rename(staging / relative, store / relative)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    verify_packages(lock, store)
    return {"added": missing, "kept": present}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--distribution", required=True)
    cli.add_argument("--user", required=True)
    cli.add_argument("--packages", type=Path, required=True, help="Folder with the archive and its lock")
    cli.add_argument("--add-missing", action="store_true", help="Update: add missing packages as the MetaPool account")
    args = cli.parse_args()
    validate_linux_user(args.user)
    if sys.platform != "linux" or os.environ.get("WSL_DISTRO_NAME") != args.distribution:
        raise RuntimeError("Run inside the explicitly selected MetaPool distribution")
    lock = json.loads((args.packages / "linux-packages-lock.json").read_text(encoding="utf-8"))
    archive = args.packages / lock["archive"]
    digest = sha256_file(archive)
    if digest != lock["archive_sha256"]:
        raise ValueError("Linux package archive differs from its lock")
    home = Path("/home") / args.user
    store = home / ".local/share/metapool"
    if args.add_missing:
        account = pwd.getpwnam(args.user)
        if os.geteuid() != account.pw_uid or account.pw_dir != str(home):
            raise RuntimeError("Run --add-missing as the MetaPool account itself")
        result = add_missing(lock, archive, store)
        print(json.dumps({"passed": True, **result, "archive_sha256": digest}))
        return
    if os.geteuid() != 0:
        raise RuntimeError("Run as root inside the explicitly selected MetaPool distribution")
    missing = [tool for tool in OS_TOOLS if not Path(tool).is_file()]
    if missing:
        raise RuntimeError("The Linux image lacks required programs: " + ", ".join(missing))
    created = False
    try:
        account = pwd.getpwnam(args.user)
    except KeyError:
        if home.exists():
            raise FileExistsError("Home folder exists without the account; it is preserved: " + str(home))
        subprocess.run(["/usr/sbin/useradd", "--create-home", "--home-dir", str(home), "--shell", "/bin/bash",
                        "--user-group", args.user], check=True, timeout=30)
        account = pwd.getpwnam(args.user)
        created = True
    if account.pw_uid <= 0 or account.pw_dir != str(home) or home.stat().st_uid != account.pw_uid:
        raise ValueError("Existing account or home belongs to someone else; nothing is changed")
    for part in ("engines", "tools"):
        if (store / part).exists():
            raise FileExistsError("Existing MetaPool storage is preserved: " + str(store / part))
    staging = home / ".local/share/.metapool-install-staging"
    if staging.exists():
        raise FileExistsError("An earlier interrupted installation left " + str(staging) + "; remove it first")
    unpack(archive, staging)
    verify_packages(lock, staging)
    for path in [home / ".local", home / ".local/share", store, staging, *staging.rglob("*")]:
        if path.exists() and path.resolve().is_relative_to(home.resolve()):
            os.chown(path, account.pw_uid, account.pw_gid, follow_symlinks=False)
    store.mkdir(parents=True, exist_ok=True)
    os.chown(store, account.pw_uid, account.pw_gid)
    for part in ("engines", "tools"):
        os.rename(staging / part, store / part)
    shutil.rmtree(staging)
    perl = subprocess.run(["/usr/bin/perl", "-e", "print $^V"], capture_output=True, text=True, timeout=30).stdout
    print(json.dumps({"passed": True, "user": account.pw_name, "uid": account.pw_uid, "account_created": created,
                      "store": str(store), "engines": sorted(lock["engines"]), "tools": sorted(lock["tools"]),
                      "archive_sha256": digest, "perl": perl, "password_set": False}))


if __name__ == "__main__":
    main()
