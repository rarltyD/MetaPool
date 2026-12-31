"""The programs MetaGenus runs, cutadapt and VSEARCH (ITSx for the ITS, Krona for its chart), and the record of every command.

They are pinned packages (scripts/build_cutadapt.py, build_vsearch.py, build_itsx.py), checked file by file before any work.
Every command runs in the folder of the analysis with the names of files as they are in it, so the line that is kept
can be typed again by hand, letter for letter.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
import re
import shlex
import signal
import subprocess
import tempfile
import threading

from metapool.engines.kaiju.registry import sha256_file
from metapool.genus.words import GenusError
from metapool.platform.process import ProcessRunner
from metapool.results.kaiju_outputs import PERL, PinnedPackage, draws_charts

TOOLS = Path(".local/share/metapool/tools")  # in the home folder
LOOK = 1.0  # seconds between two looks at what a program says of its work
PACKAGES = {"vsearch": ("vsearch/vsearch-2.33.0-linux-ubuntu24-v1", "tools.json", "vsearch-tools"),
            "cutadapt": ("cutadapt/cutadapt-5.2-cp312-linux-v1", "tools.json", "cutadapt-tools"),
            "itsx": ("itsx/itsx-1.1.3-hmmer-3.4-linux-ubuntu24-v1", "tools.json", "itsx-tools"),
            "krona": ("krona/2.8.1-metapool-v1", "krona.json", "krona-tools")}
SAID = 4000  # characters kept of what a program said


def charts_here() -> bool:
    """Whether the Krona chart can be drawn on this Linux (it needs the system's perl)."""
    return draws_charts(Path.home() / TOOLS / PACKAGES["krona"][0])


def itsx_here() -> bool:
    """Whether ITSx can run on this Linux: it is a script of the system's perl, and asks one of its usual modules."""
    try:
        return subprocess.run([PERL, "-MList::Util", "-e", "1"], stdin=subprocess.DEVNULL, capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


class Programs:
    """The programs; `commands` holds what was run, in the order it ended."""

    def __init__(self, runner: ProcessRunner, tools: Path | None = None):
        from metapool.runtime.helpers import python_command
        self.runner, self.commands, self.packages = runner, [], {}
        self._lock, self._stopped = threading.Lock(), threading.Event()
        starts = {}
        for name, (folder, manifest_name, kind) in PACKAGES.items():
            root = (tools or Path.home() / TOOLS) / folder
            if not (root / manifest_name).is_file():
                raise GenusError("The package of {program} is not installed: {folder}. It comes with the Linux packages of this version",
                                 program=name, folder=str(root))
            digest = sha256_file(root / manifest_name)
            manifest = PinnedPackage(root, manifest_name, digest, kind).verify()
            self.packages[name] = {"version": manifest["version"], "build_id": manifest["build_id"], "manifest_sha256": digest}
            starts[name] = root
        self._start = {"vsearch": [str(starts["vsearch"] / "bin/vsearch")],
                       "cutadapt": [*python_command(), "-B", str(starts["cutadapt"] / "run_cutadapt.py")],
                       "itsx": [*python_command(), "-B", str(starts["itsx"] / "run_itsx.py")],
                       # Perl walks its tables in another order every time; with these two the chart of an analysis is always the same file
                       "krona": ["/usr/bin/env", "PERL_HASH_SEED=0", "PERL_PERTURB_KEYS=0", PERL, str(starts["krona"] / "scripts/ImportText.pl")]}

    def starts(self) -> dict[str, str]:
        """How each program is started, for the record."""
        return {name: shlex.join(argv) for name, argv in self._start.items()}

    def __call__(self, step: str, folder: Path, program: str, *argv, sample: str | None = None,
                 failed: Callable[[str], GenusError | None] = lambda said: None, share: Callable[[float], None] | None = None) -> dict:
        """Runs `program argv…` in `folder`. `failed` may turn what a program that failed said into words of ours; `share` is told what
        part of its work the program says to be done."""
        if self._stopped.is_set():
            raise RuntimeError("The work is being stopped")
        argv = [str(value) for value in argv]
        record = {"step": step, **({"sample": sample} if sample else {}), "command": shlex.join([program, *argv])}
        with tempfile.TemporaryDirectory(prefix=".said-", dir=folder) as said:
            out, err = Path(said) / "out", Path(said) / "err"
            try:
                with _shares(err, share):
                    self.runner.run([*self._start[program], *argv], cwd=folder, stdout=out, stderr=err)
            except subprocess.CalledProcessError as error:
                text = _words(err.read_text("utf-8", "replace"))
                # A stop of ours is told apart by the runner. 137: one that ITSx had started was ended.
                if error.returncode in (-signal.SIGKILL, 128 + signal.SIGKILL):
                    raise GenusError("Linux ended {program} at the step «{step}»: most likely the memory ran out. Close other programs and "
                                     "begin again", program=program, step=step) from None
                raise failed(text) or GenusError("{program} failed at the step «{step}»: {said}", program=program, step=step,
                                                 said=text[-600:] or f"exit code {error.returncode}") from None
            record.update(seconds=round(self.runner.last_elapsed_seconds, 2),
                          peak_mb=round(self.runner.last_peak_rss_mb or 0), said=_words(err.read_text("utf-8", "replace")))
        with self._lock:
            self.commands.append(record)
        return record

    def note(self, step: str, command: str) -> None:
        """A line for what MetaGenus does itself and a shell does as well (joining files)."""
        with self._lock:
            self.commands.append({"step": step, "command": command})

    def stop(self) -> None:
        """Ends what runs and starts nothing more."""
        self._stopped.set()
        self.runner.stop_running()


@contextmanager
def _shares(said: Path, share: Callable[[float], None] | None) -> Iterator[None]:
    """While a program works: the last « 35%» of what it writes, looked at again and again."""
    if share is None:
        yield
        return
    ended = threading.Event()

    def look() -> None:
        last = b""
        while not ended.wait(LOOK):
            try:
                with said.open("rb") as stream:
                    stream.seek(max(0, said.stat().st_size - 200))
                    found = re.findall(rb" (\d+)%", stream.read())
            except OSError:
                continue
            if found and found[-1] != last:
                last = found[-1]
                share(int(last) / 100)
    looking = threading.Thread(target=look, daemon=True)
    looking.start()
    try:
        yield
    finally:
        ended.set()
        looking.join()


def _words(said: str) -> str:
    """What a program said without its progress lines and its greeting."""
    lines = [line.rstrip() for line in re.split(r"[\r\n]+", said)]
    keep = [line for line in lines if line and not re.search(r" \d+%$", line) and not line.startswith("https://github.com/torognes")]
    return "\n".join(keep)[-SAID:]
