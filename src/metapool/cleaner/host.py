"""Host databases of MetaCleaner: a Bowtie2 index of a host genome.

From the genome FASTA the user gives (MetaCleaner downloads nothing):
- every sequence is classed by its header: chromosome, mitochondrion (MT),
  unplaced (scaffolds, contigs, unlocalized) or other;
- kept by default: chromosomes and MT. Unplaced sequences only on request: in
  them sits bacterial DNA that would remove real microbes. If no header says
  «chromosome», everything is kept (a genome named chr1… or contig1…) and the
  summary says so;
- no MT: a warning (in many fish only the RefSeq copy has it);
- PhiX174 (cleaner/phix.py, the Illumina run control) is appended by default;
- extra FASTA files (a second host) are appended whole.
The selected FASTA is indexed with bowtie2-build-s (--seed 0) and published as
<hosts>/<id>/: host.json pins the SHA-256 of the source, the selected FASTA and
every index file, what was kept, the tool and its command. Each cleaning checks
the index against these digests.
"""

from __future__ import annotations

from dataclasses import dataclass
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Callable
import uuid

from metapool.platform.unfinished import claimed
from metapool.runtime.input import _open

SCHEMA = 1
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_UNPLACED = re.compile(r"unplaced|unlocalized|unlocalised|scaffold|contig|\brandom\b|chrUn|_alt\b|patch", re.I)
_MT = re.compile(r"mitochondri|\bchrM\b|\bMT\b|\bmtDNA\b", re.I)
_CHROMOSOME = re.compile(r"\bchromosome\b|\blinkage group\b|^chr[0-9IVXLA-Z]+\b|^(NC|CM|LR|OX|OY|OZ)_?\d", re.I)


@dataclass
class Sequence:
    name: str
    header: str
    length: int
    kind: str  # chromosome | mitochondrion | unplaced | other


def classify(header: str) -> str:
    """The kind of a genome sequence by its FASTA header (without «>»)."""
    name = header.split()[0] if header.split() else ""
    # A scaffold says what it is in its own name and number («NW_123456.1 unplaced genomic scaffold with nuclear
    # mitochondrial insertion»): that it mentions the mitochondrion does not make it one, and taking it for one
    # kept it where it was not asked for and hid that no mitochondrion was found.
    if re.match(r"(NW|NT)_\d", name) or _UNPLACED.search(header):
        return "unplaced"
    if _MT.search(header):
        return "mitochondrion"
    if _CHROMOSOME.search(header) or _CHROMOSOME.search(name):
        return "chromosome"
    return "other"


CHECK_LINES = 1 << 16  # a stop is looked for this often in a genome of tens of millions of lines


def record_name(line: bytes) -> str:
    """The name of the record of a header line («>» first): up to its first blank, as Bowtie2 cuts it. The summary
    cut the decoded header, where Unicode's other blanks end a name too, and write_selected the bytes; a sequence
    whose names differed was left out of the index without a word."""
    fields = line[1:].split()
    return fields[0].decode("utf-8", "replace") if fields else ""


def _sequences(path: Path, check: Callable[[], None] = lambda: None):
    """(name, header, length) of every record, streaming; the file is read as bytes."""
    name, header, length = "", None, 0
    with _open(path, "rb") as stream:
        for number, line in enumerate(stream):
            if number % CHECK_LINES == 0:
                check()
            if line.startswith(b">"):
                if header is not None:
                    yield name, header, length
                name, header, length = record_name(line), line[1:].decode("utf-8", "replace").strip(), 0
            elif header is not None:
                length += len(line.strip())
            elif line.strip():
                raise ValueError(f"{path.name} is not a FASTA file (no header before the first sequence)")
    if header is None:
        raise ValueError(f"{path.name} has no FASTA records")
    yield name, header, length


def summarize(path: str | Path, check: Callable[[], None] = lambda: None) -> dict:
    path = Path(path)
    items = [Sequence(name, header, length, classify(header)) for name, header, length in _sequences(path, check)]
    names = [item.name for item in items]
    if len(set(names)) != len(names):
        raise ValueError(f"{path.name} repeats a sequence name")
    kinds = {}
    for item in items:
        entry = kinds.setdefault(item.kind, {"sequences": 0, "letters": 0})
        entry["sequences"] += 1
        entry["letters"] += item.length
    return {"file": path.name, "sequences": len(items), "letters": sum(item.length for item in items),
            "kinds": kinds, "has_chromosomes": "chromosome" in kinds,
            "has_mitochondrion": "mitochondrion" in kinds, "items": items}


def selection(summary: dict, keep_unplaced: bool) -> tuple[set[str], list[str]]:
    """Names to keep, and the warnings to show."""
    warnings = []
    if not summary["has_chromosomes"]:
        keep = {item.name for item in summary["items"]}
        warnings.append("No header says «chromosome»: every sequence is kept")
    else:
        kinds = {"chromosome", "mitochondrion"} | ({"unplaced", "other"} if keep_unplaced else set())
        keep = {item.name for item in summary["items"] if item.kind in kinds}
    if not summary["has_mitochondrion"]:
        warnings.append("No mitochondrion (MT) in this FASTA: its reads would stay in the cleaned files; "
                        "add the host's MT sequence (often only the RefSeq/GCF copy has it)")
    return keep, warnings


def write_selected(source: Path, keep: set[str], extras: list[Path], destination: Path,
                   check: Callable[[], None] = lambda: None) -> dict:
    """The kept records of source, then every extra FASTA whole; plain text, LF line ends."""
    counts = {"sequences": 0, "letters": 0}
    missing = set(keep)
    with destination.open("xb") as out:
        for path, wanted in [(source, keep), *[(extra, None) for extra in extras]]:
            writing, taken = False, 0
            with _open(path, "rb") as stream:
                for number, line in enumerate(stream):
                    if number % CHECK_LINES == 0:
                        check()
                    line = line.rstrip(b"\r\n")
                    if line.startswith(b">"):
                        name = record_name(line)
                        writing = wanted is None or name in wanted
                        if wanted is not None:
                            missing.discard(name)
                        if writing:
                            counts["sequences"] += 1
                            taken += 1
                    elif writing:
                        counts["letters"] += len(line.strip())
                    if writing and line:
                        out.write(line + b"\n")
            # A file of its own that gave nothing: empty, or letters without a header above them. The database
            # would be pinned to it and hold none of it, and the host it was added for would stay in the reads.
            if wanted is None and not taken:
                raise ValueError(f"{path.name} has no sequence of its own: no FASTA record was found in it")
    if counts["sequences"] == 0:
        raise ValueError("Nothing is left to index")
    if missing:
        raise ValueError(f"{source.name} changed while it was read: {len(missing)} sequences are gone")
    return counts


def run_stoppable(argv: list[str], check: Callable[[], None]) -> tuple[int, str]:
    """(exit code, the end of what it said) of a program, with `check` asked while it runs: a host index is
    built for up to hours, and «Stop» must not wait for its end."""
    with tempfile.TemporaryFile() as said:
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=said, stderr=subprocess.STDOUT)
        try:
            while True:
                try:
                    code = process.wait(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    check()
        except BaseException:
            process.kill()
            process.wait()
            raise
        said.seek(max(0, said.seek(0, os.SEEK_END) - 4096))
        return code, said.read().decode("utf-8", "replace")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def index_memory_mb(letters: int) -> int:
    """Estimate for bowtie2-build-s: 4 bytes per letter + 256 MiB, at least 512 MiB.
    Measured on the honey bee (220.8 Mbp, 6 threads): peak 827 MB, 3.7 bytes per letter."""
    return max(512, int(letters * 4.0 / (1 << 20)) + 256)


def search_memory_mb(index_bytes: int, threads: int) -> int:
    """Estimate for bowtie2-align-s: the index plus ~40 MiB per thread and a reserve."""
    return int(index_bytes / (1 << 20) * 1.1) + 40 * threads + 256


def build_host(fasta: Path, hosts: Path, host_id: str, *, organism: str, accession: str,
               bowtie2_build: list[str], bowtie2_package: dict, keep_unplaced: bool = False,
               extras: list[Path] = (), phix: bool = True, threads: int = 4,
               available_mb: int | None = None, check: Callable[[], None] = lambda: None, claims: Path | None = None) -> Path:
    """Build and publish <hosts>/<host_id>; refuse before work if memory is short or the ID exists.
    `check` raises to stop it at any moment: nothing unfinished stays. `claims`: nor of a build that is killed (platform/unfinished.py)."""
    if not ID.fullmatch(host_id):
        raise ValueError("Host ID: Latin letters, digits, . _ - (up to 64)")
    target = hosts / host_id
    if target.exists():
        raise FileExistsError(f"Host database {host_id} already exists; choose another ID")
    summary = summarize(fasta, check)
    keep, warnings = selection(summary, keep_unplaced)
    from metapool.cleaner import phix as phix_module
    letters = sum(item.length for item in summary["items"] if item.name in keep) + (len(phix_module.SEQUENCE) if phix else 0)
    need = index_memory_mb(letters)
    if available_mb is not None and need > available_mb:
        raise MemoryError(f"Building this host index needs about {need / 1024:.1f} GiB of memory; "
                          f"Linux has {available_mb / 1024:.1f} GiB free. Build it on a PC with more memory "
                          "and carry the folder over")
    hosts.mkdir(parents=True, exist_ok=True)
    with claimed(claims, hosts / f".{host_id}.building-{uuid.uuid4().hex[:12]}") as staging:
        staging.mkdir()
        try:
            selected = staging / "host.fna"
            added = list(extras)
            if phix:
                added.append(staging / "phix.fna")
                added[-1].write_text(phix_module.fasta(), encoding="ascii", newline="\n")
            counts = write_selected(fasta, keep, added, selected, check)
            if phix:
                added[-1].unlink()
            argv = [*bowtie2_build, "--threads", str(threads), "--seed", "0", "-q", str(selected), str(staging / "host")]
            code, said = run_stoppable(argv, check)
            if code != 0:
                raise RuntimeError(f"bowtie2-build failed (exit code {code}): " + said[-600:])
            check()
            index_files = sorted(path.name for path in staging.glob("host.*.bt2*"))
            if not index_files:
                raise RuntimeError("bowtie2-build wrote no index")
            source = {"file": fasta.name, "sha256": sha256(fasta), "size_bytes": fasta.stat().st_size}
            selected_pin = {"sha256": sha256(selected), "size_bytes": selected.stat().st_size, **counts}
            selected.unlink()  # the index holds what is needed; the source digest says where it came from
            manifest = {"schema_version": SCHEMA, "kind": "metacleaner-host", "id": host_id,
                        "organism": organism, "accession": accession, "source": source,
                        "selected": selected_pin, "kept": "everything" if not summary["has_chromosomes"] else
                        ("chromosomes, mitochondrion, unplaced and other" if keep_unplaced else "chromosomes and mitochondrion"),
                        "extras": [{"file": extra.name, "sha256": sha256(extra)} for extra in extras],
                        "phix": {"accession": phix_module.ACCESSION, "sequence_sha256": phix_module.SHA256} if phix else None,
                        "summary": {key: summary[key] for key in ("sequences", "letters", "kinds",
                                                                  "has_chromosomes", "has_mitochondrion")},
                        "warnings": warnings, "index_prefix": "host",
                        "index_files": {name: sha256(staging / name) for name in index_files},
                        "index_bytes": sum((staging / name).stat().st_size for name in index_files),
                        "bowtie2": bowtie2_package, "command": argv[len(bowtie2_build):-2] + ["<selected FASTA>", "host"]}
            (staging / "host.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            for path in staging.iterdir():
                with path.open("rb") as stream:
                    os.fsync(stream.fileno())
            os.rename(staging, target)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    return target


def load_host(folder: Path, *, verify: bool = True) -> dict:
    manifest = json.loads((folder / "host.json").read_text(encoding="utf-8"))
    if manifest.get("kind") != "metacleaner-host" or manifest.get("schema_version") != SCHEMA:
        raise ValueError(f"{folder.name} is not a MetaCleaner host database")
    if verify:
        # The index is this folder's own: a prefix of another kind would search another database while every file
        # of this one is looked at and its name and sequences are published as the host.
        if manifest.get("index_prefix") != "host" or not manifest.get("index_files"):
            raise ValueError(f"Host database {folder.name}: its record does not name this folder's own index")
        for name, digest in manifest["index_files"].items():
            if sha256(folder / name) != digest:
                raise ValueError(f"Host database {folder.name}: {name} changed or is damaged")
    return manifest


def list_hosts(hosts: Path) -> list[dict]:
    found = []
    for folder in sorted(hosts.iterdir()) if hosts.is_dir() else []:
        if folder.name.startswith(".") or not (folder / "host.json").is_file():
            continue
        try:
            manifest = load_host(folder, verify=False)
            found.append({key: manifest[key] for key in ("id", "organism", "accession", "kept", "warnings")}
                         | {"letters": manifest["selected"]["letters"], "index_bytes": manifest["index_bytes"]})
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue  # a damaged folder does not hide the others
    return found


def gz_text(path: Path) -> str:
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        return stream.read()
