"""Standard Kaiju output files and a Krona chart for a finished, verified job.

Everything here post-processes the final classification with pinned upstream
programs; nothing feeds back into status, taxid or score:

* ``kaiju.out``        Kaiju columns 1–4 (status, read name, taxid, length or
                       score) with the user's read names, normalised the way
                       Kaiju itself does (cut at the first space, '/', tab, CR).
* ``kaiju.names.out``  ``kaiju-addTaxonNames -p`` on kaiju.out.
* ``summary_<rank>.tsv`` ``kaiju2table -r <rank>`` for phylum … species.
* ``kaiju.krona`` / ``krona.html``  ``kaiju2krona -u`` and KronaTools
                       ``ImportText.pl`` (standalone: works offline).

Helper programs and KronaTools are separate versioned packages (see
scripts/build_linux_helpers.py, scripts/install_krona_tools.py). Their
manifests are pinned by SHA-256 and every file is re-hashed before use.

Each of Kaiju's programs reads the whole taxonomy again: with NCBI's own that is
3.4 of the 3.5 seconds it takes, whatever the number of reads. They need only
kaiju.out of one another, so several run at a time: the same programs with
the same arguments, the same files.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import hashlib
import html
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time
from typing import Callable
from urllib.parse import quote

from metapool.engines.kaiju import registry
from metapool.results.ranks import SUMMARY_RANKS
from metapool.runtime.input import normalized_name

HELPER_TOOLS = ("kaiju2table", "kaiju-addTaxonNames", "kaiju2krona")
PERL = "/usr/bin/perl"       # runs KronaTools
PROGRAMS = 8                 # the programs one sample's files are made by, Krona's own after them
PROGRAM_SECONDS = 6 * 3600   # at most, for one of them
PROGRAM_MEMORY = 1.5         # of the size of nodes.dmp and names.dmp together
README = """MetaPool — standard Kaiju files of this analysis
================================================

kaiju.out             Kaiju format: C/U, read name, taxid, match length (MEM) or score (Greedy).
                      Read names are the original ones, cut as Kaiju does (at a space, '/' or tab).
                      An R1/R2 pair is one line.
kaiju.names.out       The same with the lineage (kaiju-addTaxonNames -p).
summary_<rank>.tsv    kaiju2table summaries at phylum, class, order, family, genus and species.
                      Percentages are of all reads/pairs, unclassified included.
krona.html            Interactive Krona chart. Opens in a web browser; no internet needed.
kaiju.krona           Data of the chart (kaiju2krona -u).
provenance.json       Versions and SHA-256 of the programs used, and the exact commands.

These files are built from the already verified final result and do not change it.
Shares are shares of reads, not of cells.
"""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


class PostprocessError(RuntimeError):
    pass


@dataclass(frozen=True)
class PinnedPackage:
    """A helper or Krona package pinned by the SHA-256 of its manifest."""
    root: Path
    manifest_name: str
    manifest_sha256: str
    kind: str

    def verify(self) -> dict:
        manifest_path = self.root / self.manifest_name
        if manifest_path.is_symlink() or sha256_file(manifest_path) != self.manifest_sha256:
            raise PostprocessError(f"Pinned {self.kind} manifest changed: {self.root}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("schema_version") != 1 or manifest.get("kind") != self.kind:
            raise PostprocessError(f"Not a {self.kind} package: {self.root}")
        if self.kind in ("kaiju-helper-tools", "kaiju-db-tools"):
            listed = {spec["path"]: spec["sha256"] for group in ("executables", "runtime_files")
                      for spec in manifest[group].values()}
            if self.kind == "kaiju-helper-tools" and not set(HELPER_TOOLS) <= set(manifest["executables"]):
                raise PostprocessError("Helper package lacks a required program")
        else:
            listed = dict(manifest["files"])
        actual = {path.relative_to(self.root).as_posix() for path in self.root.rglob("*") if path.is_file()}
        if actual != set(listed) | {self.manifest_name}:
            raise PostprocessError(f"{self.kind} file set differs from its manifest")
        for relative, expected in listed.items():
            path = self.root / relative
            if path.is_symlink() or sha256_file(path) != expected:
                raise PostprocessError(f"{self.kind} file changed: {relative}")
        return manifest

    def identity(self) -> dict:
        return {"root": str(self.root), "manifest": self.manifest_name, "manifest_sha256": self.manifest_sha256}


@dataclass(frozen=True)
class Postprocess:
    helpers: PinnedPackage
    krona: PinnedPackage | None = None

    @classmethod
    def from_config(cls, config: dict) -> "Postprocess":
        helpers = config["helpers"]
        krona = config.get("krona")
        return cls(PinnedPackage(Path(helpers["root"]), "tools.json", helpers["manifest_sha256"], "kaiju-helper-tools"),
                   PinnedPackage(Path(krona["root"]), "krona.json", krona["manifest_sha256"], "krona-tools")
                   if krona else None)

    def verify(self) -> None:
        self.helpers.verify()
        if self.krona is not None:
            self.krona.verify()


def draws_charts(krona: Path) -> bool:
    """Whether this Linux can run KronaTools: it has perl, and perl has the modules the script asks for (some
    systems bring them apart from perl). Without arguments the script only says how it is used."""
    try:
        return subprocess.run([PERL, str(krona / "scripts/ImportText.pl")], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def chart_label(value: str) -> str:
    """The name of a sample in a chart, in one short line; ImportText divides its arguments at commas."""
    cleaned = re.sub(r"[\x00-\x1f,\s]+", " ", value).strip()
    return cleaned[:80] or "sample"


def chart_sets(labels) -> list[str]:
    """The names of the data sets of one chart, each different from the others. A chart's name holds no comma and no
    more than 80 letters (`chart_label`), so «River, East» and «River East» would be one name in the chart's list of
    samples, and the reader could not tell which is which."""
    names = [chart_sample(label) for label in labels]
    taken, seen, found = set(names), {}, []
    for name in names:
        number, new = seen.get(name, 0) + 1, name
        if number > 1:
            while (new := f"{name} ({number})") in taken:      # a sample can be called «S (2)» itself
                number += 1
            taken.add(new)
        seen[name] = number
        found.append(new)
    return found


def chart_middle(value: str) -> str:
    """The name in the middle of a chart (-n), as KronaTools must be given it: it stands in an attribute of the page as it is."""
    return html.escape(chart_label(value), quote=False).replace('"', "&quot;")


def chart_sample(value: str) -> str:
    """The name of a data set of a chart, as KronaTools must be given it: it cuts a name at a quotation mark, and its page reads
    the name twice as HTML, made safe for that by KronaTools itself but for the ampersands."""
    return chart_label(value).replace("&", "&amp;amp;").replace('"', "&quot;")


def write_kaiju_out(report_database: Path, destination: Path, check: Callable[[], None]) -> int:
    """User read names in input order, from the already validated report.

    Multi-threaded Kaiju writes lines in completion order, so the raw
    classification cannot be zipped with the ordinal mapping; the report's
    objects table holds exactly one checked row per input object.
    """
    count = 0
    db = sqlite3.connect("file:" + quote(str(Path(report_database).resolve()), safe="") + "?mode=ro", uri=True)
    try:
        with destination.open("w", encoding="utf-8", newline="\n") as out:
            for status, header, taxid, metric in db.execute(
                    "SELECT status, header1, taxid, metric FROM objects ORDER BY ordinal"):
                count += 1
                if count % 4096 == 0:
                    check()
                name = normalized_name(header)
                out.write(f"C\t{name}\t{taxid}\t{metric}\n" if status == "C" else f"U\t{name}\t0\n")
    finally:
        db.close()
    return count


def program_mb(nodes: Path, names: Path) -> float:
    """Memory one of Kaiju's table programs takes, by the taxonomy it reads: measured 717 MiB with NCBI's, whose two
    files are 528."""
    return PROGRAM_MEMORY * (Path(nodes).stat().st_size + Path(names).stat().st_size) / 2 ** 20 + 32


def programs_at_once(nodes: Path, names: Path, *, processors: int, memory_mb: float | None = None) -> int:
    """How many of these programs may run at a time on so many processors and in so much memory."""
    fit = PROGRAMS if memory_mb is None else int(memory_mb // program_mb(nodes, names))
    return max(1, min(PROGRAMS, processors, fit))


def _start(argv: list[str], cwd: Path | None, errors) -> subprocess.Popen:
    # In a session of its own, as an engine: a job that is continued after MetaPool was killed outright finds it by
    # that and stops it (process.stop_left_behind).
    return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors, cwd=cwd,
                            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C", "LANG": "C"}, start_new_session=True)


def run_programs(programs: list[list[str]], commands: list, check: Callable[[], None], *, at_once: int = 1,
                 cwd: Path | None = None) -> None:
    """Runs the programs, `at_once` of them at a time, and records each in `commands`, in the order given whatever
    the order in which they ended. When one fails, no more are started, those after it are stopped and those before
    it run to their end: the error is that of the first one in the order given, as when they ran one by one."""
    waiting, running, records = deque(enumerate(programs)), {}, {}
    failed: int | None = None
    try:
        while running or (waiting and failed is None):
            check()
            while waiting and failed is None and len(running) < at_once:
                number, argv = waiting.popleft()
                errors = tempfile.TemporaryFile()
                try:
                    running[number] = (_start(argv, cwd, errors), errors, time.monotonic())
                except BaseException:
                    errors.close()
                    raise
            try:
                running[min(running)][0].wait(timeout=0.05)  # no longer: another may end, or the user may stop it
            except subprocess.TimeoutExpired:
                pass
            for number, (process, errors, started) in list(running.items()):
                code = process.poll()
                if code is None:
                    if failed is not None and number > failed:
                        _end(running.pop(number))
                    elif time.monotonic() - started > PROGRAM_SECONDS:
                        raise subprocess.TimeoutExpired(programs[number], PROGRAM_SECONDS)
                    continue
                # Only the end of it is kept, so only the end of it is read: a program that says the same thing
                # of every read (a taxonomy without 10239) can leave a file of many gigabytes behind.
                errors.seek(max(0, errors.seek(0, os.SEEK_END) - 32768))
                said = errors.read().decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
                errors.close()
                del running[number]
                records[number] = {"argv": programs[number], "cwd": str(cwd) if cwd else None, "returncode": code,
                                   "stderr": said[-4000:]}
                if code:
                    failed = number if failed is None else min(failed, number)
    finally:
        for one in running.values():
            _end(one)
    commands.extend(records[number] for number in sorted(records))
    if failed is not None:
        raise PostprocessError(f"{Path(programs[failed][0]).name} failed ({records[failed]['returncode']}): "
                               f"{records[failed]['stderr'][-500:]}")


def _end(running: tuple) -> None:
    process, errors, _ = running
    process.kill()
    process.wait()
    errors.close()


def build_kaiju_outputs(destination: Path, *, report: Path, classification: Path, metadata: Path, nodes: Path,
                        names: Path, postprocess: Postprocess, label: str, at_once: int = 1,
                        check_cancelled: Callable[[], None] | None = None) -> dict:
    """at_once: how many of Kaiju's programs may run at a time (programs_at_once)."""
    check = check_cancelled or (lambda: None)
    postprocess.verify()
    destination.mkdir()
    commands = []

    kaiju_out = destination / "kaiju.out"
    objects = write_kaiju_out(report / "results.sqlite", kaiju_out, check)
    tool = lambda name: str(postprocess.helpers.root / "bin" / name)
    taxonomy = ["-t", str(nodes), "-n", str(names)]
    # Results in this folder go to the user unchanged; we only record argv.
    programs = [[tool("kaiju-addTaxonNames"), *taxonomy, "-p", "-i", str(kaiju_out),
                 "-o", str(destination / "kaiju.names.out")]]
    for rank in SUMMARY_RANKS:
        programs.append([tool("kaiju2table"), *taxonomy, "-r", rank, "-o", str(destination / f"summary_{rank}.tsv"),
                         str(kaiju_out)])
    krona_text = destination / "kaiju.krona"
    if postprocess.krona is not None:
        programs.append([tool("kaiju2krona"), *taxonomy, "-u", "-i", str(kaiju_out), "-o", str(krona_text)])
    run_programs(programs, commands, check, at_once=at_once)
    files = ["kaiju.out", "kaiju.names.out", *(f"summary_{rank}.tsv" for rank in SUMMARY_RANKS)]
    krona_missing = None
    if postprocess.krona is not None:
        # kaiju2krona.cpp:156 skips objects whose assigned taxid has no
        # scientific name. Keep Kaiju's file, but never hide the shortfall.
        charted = sum(int(line.split("\t", 1)[0]) for line in krona_text.read_text(encoding="utf-8").splitlines()
                      if line.strip() and not line.startswith("#"))
        krona_missing = objects - charted
        if krona_missing < 0:
            raise PostprocessError("Krona data counts more objects than the analysis has")
        run_programs([[PERL, str(postprocess.krona.root / "scripts/ImportText.pl"),
                       "-o", str(destination / "krona.html"), "-n", chart_middle(label), str(krona_text)]], commands, check)
        files += ["kaiju.krona", "krona.html"]
    for name in files:
        if not (destination / name).is_file():
            raise PostprocessError("Expected output is missing: " + name)
    readme = README
    if krona_missing:
        readme += (f"\nNOTE: {krona_missing} objects are missing from the Krona chart: their final taxid has no "
                   "scientific name in names.dmp, and kaiju2krona skips such lines. All other files include them.\n")
    (destination / "README.txt").write_text(readme, encoding="utf-8", newline="\n")
    provenance = {"schema_version": 1, "objects": objects, "label": chart_label(label),
                  "krona_objects_missing_unnamed_taxid": krona_missing,
                  "helpers": postprocess.helpers.identity(),
                  "krona": postprocess.krona.identity() if postprocess.krona else None,
                  # the taxonomy is the database's own file: read once, looked at again for each sample
                  "inputs": {"classification_sha256": sha256_file(classification),
                             "metadata_sha256": sha256_file(metadata), "nodes_sha256": registry.sha256_file(nodes),
                             "names_sha256": registry.sha256_file(names)},
                  "commands": commands, "files": {name: sha256_file(destination / name) for name in files}}
    (destination / "provenance.json").write_text(json.dumps(provenance, indent=2, ensure_ascii=False) + "\n",
                                                 encoding="utf-8", newline="\n")
    check()
    return provenance


def build_batch_outputs(destination: Path, *, samples_root: Path, samples: list[tuple[str, str]], nodes: Path,
                        names: Path, postprocess: Postprocess, at_once: int = 1,
                        check_cancelled: Callable[[], None] | None = None) -> dict:
    """kaiju2table over all samples and one multi-dataset Krona chart.

    ``samples`` lists (folder name under samples_root, label); every folder
    already has kaiju/kaiju.out and kaiju/kaiju.krona from build_kaiju_outputs.
    Relative paths keep the kaiju2table ``file`` column short and stable.
    """
    check = check_cancelled or (lambda: None)
    postprocess.verify()
    destination.mkdir(exist_ok=True)
    commands = []
    tool = lambda name: str(postprocess.helpers.root / "bin" / name)
    outputs = [f"{folder}/kaiju/kaiju.out" for folder, _ in samples]
    programs = [[tool("kaiju2table"), "-t", str(nodes), "-n", str(names), "-r", rank,
                 "-o", str(destination / f"summary_{rank}.tsv"), *outputs] for rank in SUMMARY_RANKS]
    files = [f"summary_{rank}.tsv" for rank in SUMMARY_RANKS]
    if postprocess.krona is not None:
        datasets = [f"{folder}/kaiju/kaiju.krona,{name}"
                    for (folder, _), name in zip(samples, chart_sets(label for _, label in samples))]
        programs.append([PERL, str(postprocess.krona.root / "scripts/ImportText.pl"),
                         "-o", str(destination / "krona.html"), "-n", "MetaPool", *datasets])
        files.append("krona.html")
    run_programs(programs, commands, check, at_once=at_once, cwd=samples_root)
    provenance = {"schema_version": 1, "samples": [{"folder": f, "label": l} for f, l in samples],
                  "helpers": postprocess.helpers.identity(),
                  "krona": postprocess.krona.identity() if postprocess.krona else None,
                  "commands": commands, "files": {name: sha256_file(destination / name) for name in files}}
    (destination / "kaiju_provenance.json").write_text(json.dumps(provenance, indent=2, ensure_ascii=False) + "\n",
                                                       encoding="utf-8", newline="\n")
    return provenance
