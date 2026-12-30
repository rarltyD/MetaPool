"""Read-only, per-user WSL inventory and an explicitly selected Linux smoke.

An installed WSL package, successful ``--status``, or registered distribution
does not prove Linux can run. Only an explicit registered distribution whose
``/bin/true`` exits successfully receives ``ready``. This is not an engine
compatibility check and never installs, selects a default, or changes WSL.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
import ctypes
import getpass
import math
import os
import re
import shutil
import subprocess
import time
from typing import Literal


WslState = Literal["not_installed", "installed", "no_distro", "runtime_unavailable", "ready"]


def decode_wsl_output(value: bytes | str | None) -> str:
    """WSL's redirected Windows output is often UTF-16LE without a BOM."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.lstrip("\ufeff").rstrip("\x00")
    if value.startswith((b"\xff\xfe", b"\xfe\xff")):
        return value.decode("utf-16", errors="replace").rstrip("\x00")
    # NULs in alternating positions identify the ASCII portions of UTF-16LE.
    # Do not use the console locale: UTF-8 is also emitted by newer WSL tools.
    odd_bytes = value[1::2]
    utf16_script_page = (len(value) >= 4 and len(value) % 2 == 0
                         and all(byte in {3, 4, 5} for byte in odd_bytes))
    if len(value) >= 2 and (b"\x00" in value or utf16_script_page):
        text = value.decode("utf-16-le", errors="replace")
    else:
        try:
            text = value.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = value.decode("utf-16-le" if len(value) % 2 == 0 else "utf-8", errors="replace")
    return text.lstrip("\ufeff").rstrip("\x00")


def _current_user() -> str:
    # Environment USERNAME/getpass may describe the desktop user even when the
    # process token belongs to the sandbox. WSL registration is token-specific.
    if os.name == "nt":
        from ctypes import wintypes
        size = wintypes.DWORD(257)
        buffer = ctypes.create_unicode_buffer(size.value)
        function = ctypes.WinDLL("advapi32", use_last_error=True).GetUserNameW
        function.argtypes = [wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        function.restype = wintypes.BOOL
        if function(buffer, ctypes.byref(size)):
            return buffer.value
        return "unknown Windows token user"
    return getpass.getuser()


@dataclass(frozen=True)
class WslCommandFact:
    argv: tuple[str, ...]
    exit_code: int | None
    stdout: str
    stderr: str
    elapsed_seconds: float
    timed_out: bool = False
    error: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and self.error is None

    def to_dict(self) -> dict:
        return {"argv": list(self.argv), "exit_code": self.exit_code,
                "stdout": self.stdout, "stderr": self.stderr,
                "elapsed_seconds": self.elapsed_seconds,
                "timed_out": self.timed_out, "error": self.error}


@dataclass(frozen=True)
class WslReadiness:
    state: WslState
    captured_utc: str
    current_user: str
    executable: str | None
    distributions: tuple[str, ...]
    selected_distribution: str | None
    reason: str
    commands: tuple[WslCommandFact, ...]

    @property
    def ready(self) -> bool:
        return self.state == "ready"

    @property
    def executable_present(self) -> bool:
        return self.executable is not None

    @property
    def installed(self) -> bool:
        # Windows can ship wsl.exe as an installation shim before the WSL
        # package/runtime exists. Its presence alone is not installation proof.
        return bool(self.distributions) or any(fact.argv[-1:] == ("--version",)
                                               and fact.succeeded and fact.stdout.strip()
                                               for fact in self.commands)

    def to_dict(self) -> dict:
        version = next((fact for fact in self.commands if fact.argv[-1:] == ("--version",)), None)
        # Preserve component labels rather than relying on an English locale.
        versions = {}
        if version is not None and version.succeeded:
            for line in version.stdout.splitlines():
                match = re.fullmatch(r"\s*([^:\r\n]+):\s*(\d+\.[0-9A-Za-z._+-]+)\s*", line)
                if match:
                    versions[match[1].strip()] = match[2]
        return {"schema_version": 1, "state": self.state, "ready": self.ready,
                "installed": self.installed, "executable_present": self.executable_present,
                "captured_utc": self.captured_utc,
                "current_user": self.current_user,
                "registration_scope": "Current Windows process-token user; not a machine-wide distro inventory",
                "executable": self.executable, "versions": versions,
                "distributions": list(self.distributions),
                "selected_distribution": self.selected_distribution,
                "reason": self.reason,
                "commands": [fact.to_dict() for fact in self.commands],
                "system_changes": False, "automatic_fallback": False,
                "limitations": ["A successful WSL status command does not prove runtime readiness.",
                                "ready only confirms /bin/true in the explicitly selected distribution.",
                                "Linux Kaiju, index compatibility, cancellation and RAM control are not checked."]}


def _capture(argv: tuple[str, ...], timeout: float) -> WslCommandFact:
    started = time.monotonic()
    kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    try:
        result = subprocess.run(list(argv), shell=False, capture_output=True,
                                timeout=timeout, check=False, **kwargs)
        return WslCommandFact(argv, result.returncode, decode_wsl_output(result.stdout),
                              decode_wsl_output(result.stderr), time.monotonic() - started)
    except subprocess.TimeoutExpired as error:
        return WslCommandFact(argv, None, decode_wsl_output(error.stdout),
                              decode_wsl_output(error.stderr), time.monotonic() - started,
                              timed_out=True, error="WSL probe exceeded its timeout")
    except OSError as error:
        return WslCommandFact(argv, None, "", "", time.monotonic() - started,
                              error=f"{type(error).__name__}: {error}")


def probe_wsl(*, selected_distribution: str | None = None,
              timeout: float = 15.0) -> WslReadiness:
    """Inventory WSL; run Linux only with an exact explicit registered name.

    Each of at most four commands has the requested timeout, limited to 60 s.
    Ordinary inventory therefore never starts a distribution or runs Linux.
    Call this under the desktop user's account to inspect that user's distros.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0 < timeout <= 60:
        raise ValueError("WSL probe timeout must be finite and between 0 and 60 seconds")
    if selected_distribution is not None:
        if not isinstance(selected_distribution, str) or not selected_distribution or any(char in selected_distribution for char in "\x00\r\n"):
            raise ValueError("An explicit distribution must be one nonempty name")
    captured = datetime.now(timezone.utc).isoformat()
    user = _current_user()
    executable = shutil.which("wsl.exe")
    if executable is None:
        return WslReadiness("not_installed", captured, user, None, (), selected_distribution,
                            "wsl.exe was not found on the current process PATH", ())
    commands = [_capture((executable, "--version"), timeout),
                _capture((executable, "--status"), timeout),
                _capture((executable, "--list", "--quiet"), timeout)]
    inventory = commands[-1]
    # The quiet list is the CLI registration inventory, not translated status
    # prose. A failed/partial inventory must not authorize a Linux launch.
    distributions = tuple(dict.fromkeys(line.strip() for line in inventory.stdout.splitlines()
                                        if line.strip())) if inventory.succeeded else ()
    if not inventory.succeeded:
        state, reason = "runtime_unavailable", "The current user's distribution inventory failed"
    elif not distributions and not (commands[0].succeeded and commands[0].stdout.strip()):
        state, reason = "runtime_unavailable", "wsl.exe exists, but the WSL package was not confirmed and no distribution is registered"
    elif not distributions:
        state, reason = "no_distro", "No distributions are registered for the current Windows user"
    elif selected_distribution is None:
        state, reason = "installed", "Distributions are registered; no explicit Linux smoke was requested"
    elif selected_distribution not in distributions:
        state, reason = "installed", "The explicitly selected distribution is not registered for this user; Linux was not started"
    else:
        smoke = _capture((executable, "--distribution", selected_distribution,
                          "--exec", "/bin/true"), timeout)
        commands.append(smoke)
        if smoke.succeeded:
            state, reason = "ready", "Linux /bin/true succeeded in the explicitly selected registered distribution"
        else:
            state, reason = "runtime_unavailable", "Linux /bin/true failed in the explicitly selected registered distribution"
    return WslReadiness(state, captured, user, executable, distributions,
                        selected_distribution, reason, tuple(commands))
