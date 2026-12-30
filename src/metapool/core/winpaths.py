"""Keep Windows filesystem I/O separate from display and WSL path spelling.

An extended-length root must be used before adding descendants: a short root
can acquire long marker, temporary, result or quarantine names. This changes
only the path passed to filesystem APIs, never Windows policy or permissions.
These helpers are spelling conversions, not containment or alias validation.
"""

import ntpath
import os
from pathlib import Path
import re


def _windows_public_string(value: str) -> str:
    if value.startswith("\\\\?\\"):
        tail = value[4:]
        if re.fullmatch(r"[A-Za-z]:\\.*", tail, re.DOTALL):
            return tail
        if tail[:4].casefold() == "unc\\":
            unc = "\\\\" + tail[4:]
            drive, _ = ntpath.splitdrive(unc)
            if len(drive.split("\\")) == 4 and all(drive.split("\\")[2:]):
                return unc
        raise ValueError("Unsupported Windows device path; select a local drive or UNC file path")
    if value.startswith(("\\\\.\\", "\\??\\")):
        raise ValueError("Unsupported Windows device path; select a local drive or UNC file path")
    return value


def _windows_io_string(value: str) -> str:
    """Convert an absolute ordinary drive/UNC path; reject opaque devices."""
    value = ntpath.normpath(_windows_public_string(value))
    drive, tail = ntpath.splitdrive(value)
    if re.fullmatch(r"[A-Za-z]:", drive) and tail.startswith("\\"):
        return "\\\\?\\" + value
    if (drive.startswith("\\\\") and len(drive.split("\\")) == 4
            and all(drive.split("\\")[2:]) and (not tail or tail.startswith("\\"))):
        return "\\\\?\\UNC\\" + value[2:]
    raise ValueError("Windows filesystem I/O requires an absolute drive or UNC path")


def io_path(value: str | Path) -> Path:
    """Return an absolute extended-length Path on Windows, unchanged on POSIX."""
    if os.name != "nt":
        return Path(value)
    ordinary = _windows_public_string(str(Path(value)))
    return Path(_windows_io_string(os.path.abspath(ordinary)))


def public_path(value: str | Path) -> Path:
    """Return ordinary path spelling for WSL mapping, provenance and display."""
    if os.name != "nt":
        return Path(value)
    return Path(_windows_public_string(str(Path(value))))
