"""MetaPool on the computer's own Linux: no WSL, no separate system or account.

The same worker, client, runtimes and packages as on Windows. What differs is named here:

- `NATIVE` stands where a WSL system's name stands, in the worker's manifest and configuration;
- MetaPool's home, the folder that holds the runtimes (metapool-wsl-runtime-vN) and the packages
  (.local/share/metapool), is the folder chosen at installation, on any disk of the computer, not
  only the account's home;
- the account is known by its number alone: MetaPool's bundled Python brings its own C library, which
  cannot ask a network directory (LDAP, SSSD) for a name, and the records need no name;
- files are ordinary absolute paths, not Windows drives under /mnt.
"""
from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
import sys

NATIVE = "this Linux"     # with a space: no WSL system can have this name
# The windows ask this: MetaPool's window runs on Linux itself, so its worker is on the same computer
HERE = sys.platform.startswith("linux")


def is_native(distribution) -> bool:
    return distribution == NATIVE


def system_name() -> str:
    """What this Linux calls itself, e.g. «Ubuntu 24.04.5 LTS»."""
    try:
        for line in Path("/etc/os-release").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("PRETTY_NAME="):
                return line.partition("=")[2].strip().strip("\"'") or "Linux"
    except OSError:
        pass
    return "Linux"


def account_name(uid: int) -> str:
    """The name of an account in MetaPool's records."""
    return "root" if uid == 0 else f"uid{uid}"


def local_path(value) -> PurePosixPath:
    """A canonical absolute path of this computer; ValueError for anything else."""
    if not isinstance(value, str) or not 1 < len(value) <= 4096 or any(char in value for char in "\0\r\n"):
        raise ValueError("A path must be one absolute path")
    path = PurePosixPath(value)
    if not path.is_absolute() or path.as_posix() != value or value.startswith("//") or ".." in path.parts:
        raise ValueError("A path must be absolute and canonical, without traversal")
    return path


def dividers(home: str | Path) -> list[str]:
    """What in a folder's name MetaPool's tools would take for the end of a path: mpmem's packs are one value
    divided by commas, a pass of mpgreedy is REQUESTS:FOLD, a list of chunks has a line and a tab each. In such a
    folder an analysis would end at its first pass, so none is chosen as MetaPool's home."""
    signs = {":": "a colon", ",": "a comma", "\n": "a line break", "\t": "a tab"}
    return [name for sign, name in signs.items() if sign in str(home)]


def account(home: str | Path) -> dict:
    """The running account and MetaPool's home, which must belong to it."""
    uid = os.getuid()
    if os.geteuid() != uid:
        raise ValueError("The real and effective Linux accounts differ")
    folder = Path(local_path(str(home)))
    if not folder.is_dir() or folder.stat().st_uid != uid:
        raise ValueError(f"MetaPool's folder {folder} must exist and belong to the account that runs MetaPool")
    return {"username": account_name(uid), "uid": uid, "home": str(folder)}
