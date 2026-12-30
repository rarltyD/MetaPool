"""Shared pieces of the protein references (packed proteins, Greedy, MEM v2 results).

Limits and errors, file hashing, line and record readers, the SQLite reference type and
lineage helpers used by results/greedy_replay.py and results/packed_reference.py, and
MemReplaySummary. MEM itself is runtime/mem_v2_jobs.py and native/mem_merge/mpmem.cpp.
"""

from dataclasses import dataclass
import gzip
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Callable

from metapool.engines.kaiju.registry import _read_sha256, cached_sha256
from metapool.kaiju_pins import MEM_BUILDER_PROFILE


BUILDER_PROFILE = MEM_BUILDER_PROFILE
AMINO_ACIDS = frozenset("ACDEFGHIKLMNPQRSTVWY")
_AMINO_BYTES = b"ACDEFGHIKLMNPQRSTVWY"
_BLANKS = b" \t\r\n"


class MemReplayError(ValueError):
    pass


@dataclass(frozen=True)
class ReplayLimits:
    max_line_bytes: int = 2 * 1024 * 1024
    max_record_bytes: int = 4 * 1024 * 1024
    max_protein_residues: int = 1024 * 1024
    max_fragment_residues: int = 1024 * 1024
    max_state_bytes: int = 8 * 1024 * 1024 * 1024
    max_taxonomy_depth: int = 4096

    def __post_init__(self):
        for value in self.__dict__.values():
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError("Replay limits must be positive integers")


def _noop():
    pass


def _hash(path: Path, check: Callable[[], None], *, drop_cache: bool = False) -> str:
    # unchanged files are read once per process (and once at all with a hash store)
    return cached_sha256(path, lambda path: _read_sha256(path, check, drop_cache=drop_cache))


def _lines(path: Path, limit: int, *, compressed=False):
    opener = gzip.open if compressed and path.suffix == ".gz" else open
    with opener(path, "rb") as stream:
        for number in range(1, 1 << 63):
            line = stream.readline(limit + 1)
            if not line:
                break
            if len(line) > limit:
                raise MemReplayError(f"{path}:{number}: line exceeds the supported bound")
            if not line.endswith(b"\n"):
                raise MemReplayError(f"{path}:{number}: truncated final line")
            yield number, line


def _integer(value, label: str, *, minimum=0) -> int:
    if isinstance(value, bool):
        raise MemReplayError(f"Invalid {label}")
    if isinstance(value, str):
        if not (value.isascii() and value.isdigit()):  # same as [0-9]+, without a regex per field
            raise MemReplayError(f"Invalid {label}")
        value = int(value)
    if not isinstance(value, int) or not minimum <= value <= 0x7fffffffffffffff:
        raise MemReplayError(f"Invalid/unsupported {label}")
    return value


def _connect(path: Path) -> sqlite3.Connection:
    if path.exists():
        raise FileExistsError("Replay state already exists; implicit overwrite/resume is forbidden")
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("PRAGMA cache_size=-8192")
    db.execute("PRAGMA temp_store=FILE")
    db.execute("PRAGMA mmap_size=0")
    db.execute("PRAGMA threads=1")
    return db


def _quota(path: Path, limits: ReplayLimits) -> None:
    # The state guard is sampled after bounded rows, not a hard filesystem quota.
    total = sum(candidate.stat().st_size for candidate in
                (path, Path(str(path) + "-journal"), Path(str(path) + "-wal")) if candidate.exists())
    if total > limits.max_state_bytes:
        raise MemReplayError("Replay disk state exceeds the configured limit; no output was truncated")


@dataclass(frozen=True)
class MemReference:
    path: Path
    sha256: str
    parts: tuple[str, ...]
    records: int
    limits: ReplayLimits

    def verify(self, check_cancelled: Callable[[], None] | None = None) -> None:
        check = check_cancelled or _noop
        if _hash(self.path, check) != self.sha256:
            raise MemReplayError("Prepared MEM reference state changed")
        db = sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True)
        try:
            pins = json.loads(db.execute("SELECT value FROM metadata WHERE key='source_files'").fetchone()[0])
            for pin in pins:
                check()
                if _hash(Path(pin["path"]), check) != pin["sha256"]:
                    raise MemReplayError("Pinned MEM provenance changed: " + pin["path"])
        finally:
            db.close()


def _lineage(db: sqlite3.Connection, taxid: int, depth_limit: int, schema="main") -> list[int]:
    lineage, seen = [], set()
    for _ in range(depth_limit):
        if taxid in seen:
            raise MemReplayError("Taxonomy cycle")
        seen.add(taxid)
        lineage.append(taxid)
        row = db.execute(f"SELECT parent FROM {schema}.parents WHERE node=?", (taxid,)).fetchone()
        if row is None:
            raise MemReplayError(f"Taxid {taxid} absent from pinned taxonomy")
        if row[0] == taxid:
            if taxid != 1:
                raise MemReplayError("Disconnected taxonomy root")
            return lineage
        taxid = row[0]
    raise MemReplayError("Taxonomy depth exceeds the supported bound")


def _records(path: Path, limits: ReplayLimits):
    raw, token, sequence, length = bytearray(), None, [], 0

    def finish():
        if not length:
            raise MemReplayError("Empty prepared protein")
        return token, b"".join(sequence).decode("ascii"), hashlib.sha256(raw).hexdigest()

    for _, line in _lines(path, limits.max_line_bytes):
        if line.startswith(b">"):
            if token is not None:
                yield finish()
            header = line[1:].rstrip(b"\r\n")
            if not header or header[0] in b" \t" or any(c < 32 and c != 9 or c == 127 for c in header):
                raise MemReplayError("Prepared protein header contains a leading blank/control character")
            try:
                token = re.split(rb"[ \t]", header, maxsplit=1)[0].decode("ascii")
                header.decode("ascii")
            except UnicodeDecodeError as error:
                raise MemReplayError("Prepared protein headers must be ASCII") from error
            if len(token) > 255 or not re.fullmatch(r"[^\s]+_[0-9]+", token):
                raise MemReplayError("Prepared token requires accession_taxid, at most 255 bytes")
            _integer(token.rsplit("_", 1)[1], "protein taxid", minimum=1)
            raw, sequence, length = bytearray(line), [], 0
        else:
            if token is None:
                raise MemReplayError("Protein sequence precedes its header")
            # Whole-line bytes operations (C speed) with the same rules as a per-letter check.
            if not line.isascii():
                raise MemReplayError("Prepared proteins must be canonical ASCII residues")
            residues = line.translate(None, _BLANKS)
            if residues and not residues.isalpha():
                raise MemReplayError("Unsupported prepared sequence character")
            residues = residues.upper()
            if residues.translate(None, _AMINO_BYTES):
                raise MemReplayError("MEM suffix ordering supports only the 20 canonical amino acids")
            length += len(residues)
            if length > limits.max_protein_residues:
                raise MemReplayError("A protein exceeds the supported in-memory record bound")
            sequence.append(residues)
            raw.extend(line)
        if len(raw) > limits.max_record_bytes:
            raise MemReplayError("A prepared record exceeds the supported byte bound")
    if token is not None:
        yield finish()


@dataclass(frozen=True)
class MemReplaySummary:
    objects: int
    classified: int
    parts: int


