"""Packed protein reference for all-parts Greedy replay (no protein copy in SQLite).

The Greedy coordinator needs, per database part, the record count and residues
(index header check, BWT length), and per record its global ordinal, token,
taxid, length and text (occurrence checks and the global suffix order of
occurrences). prepare_reference used to load every protein into SQLite; here
each part is packed once into flat files read through mmap:

    <part>.seq   residues, records concatenated (no separators)
    <part>.off   uint64 LE offsets, records + 1 (record i = seq[off[i]:off[i+1]])
    <part>.ord   uint64 LE global 1-based ordinals (same layout as mpmem pack)
    <part>.tax   uint64 LE taxids
    <part>.names tokens, '\\n'-terminated; <part>.noff uint64 LE offsets, records + 1

Local ordinals follow the part FASTA order (Kaiju seqTermOrder). The same
validation as prepare_reference applies: contiguous global ledger ordinals, the
part file equal to its ledger rows (token, taxid, length, raw-record SHA-256),
the 20 canonical amino acids, a connected taxonomy. Only the taxonomy (node →
parent) is kept in a small SQLite file.

Databases carry this pack themselves (PackWriter, folder
proteins/, manifest with relative paths): the builder writes it while it
distributes the records, so the part FASTA files and the JSON ledger are not
kept and MEM v2 and Greedy read the same files. Older packages get one cached
pack per exact source set (cached_packed_reference), shared by both modes.
"""
from __future__ import annotations

from array import array
from dataclasses import dataclass
import hashlib
import json
import mmap
import os
from pathlib import Path
import re
import shutil
import sqlite3
from typing import Callable, Mapping
import uuid

from metapool.core.files import folder_id, set_aside
from metapool.engines.kaiju.registry import hash_files, parallel_files
from metapool.results import residue_codec as codec
from metapool.results.mem_replay import (BUILDER_PROFILE, MemReplayError, ReplayLimits, _AMINO_BYTES, _BLANKS,
                                         _connect, _hash, _integer, _lineage, _lines, _noop, _records)

SUFFIXES = ("seq", "off", "ord", "tax", "names", "noff")
KIND = "metapool-packed-protein-reference-v1"
# v2: the residues three per 13 bits (results/residue_codec.py) in
# <part>.r13 instead of <part>.seq; every other file is unchanged (offsets count
# letters). A new kind, so earlier versions refuse such a database cleanly.
KIND_V2 = "metapool-packed-protein-reference-v2"
PACKED_SUFFIX = "r13"
PLAIN, PACKED = "plain", codec.ENCODING
# Native coordinator builds that read <part>.r13; earlier ones open only <part>.seq.
PACKED_RESIDUE_BUILDS = frozenset({"mpmem-v3-linux-ubuntu24-v1", "mpgreedy-v3-linux-ubuntu24-v1",
                                   "mpmem-v4-linux-ubuntu24-v1", "mpgreedy-v4-linux-ubuntu24-v1",
                                   "mpgreedy-v5-linux-ubuntu24-v1",  # v5: B checks in one batch
                                   "mpgreedy-v6-linux-ubuntu24-v1",  # v6: score sets
                                   "mpgreedy-v7-linux-ubuntu24-v1",  # v7: compact B rows
                                   "mpgreedy-v8-linux-ubuntu24-v1",  # v8: a faster fold
                                   "mpgreedy-v9-linux-ubuntu24-v1",  # v9: prepare
                                   "mpgreedy-v10-linux-ubuntu24-v1",  # v10: level tables
                                   "mpgreedy-v11-linux-ubuntu24-v1",  # v11: page by page
                                   "mpgreedy-v12-linux-ubuntu24-v1",  # v12: damaged files refused
                                   "mpgreedy-v12-linux-ubuntu24-v2",
                                   "mpmem-v5-linux-ubuntu24-v1",  # v5: the single pass
                                   "mpmem-v6-linux-ubuntu24-v1",  # v6: page by page
                                   "mpmem-v7-linux-ubuntu24-v1",  # v7: damaged files refused
                                   "mpmem-v7-linux-ubuntu24-v2"})


def native_reads(encoding: str, package) -> bool:
    """The pinned mpmem/mpgreedy package reads residues of this encoding."""
    return encoding == PLAIN or (package is not None and Path(package.root).name in PACKED_RESIDUE_BUILDS)


def pack_encoding(manifest: str | Path) -> str:
    """Residue encoding named by a pack manifest (read alone, before any hashing;
    database_packed_reference checks the pack itself)."""
    data = json.loads(Path(manifest).read_text(encoding="utf-8"))
    return data.get("residue_encoding", "unknown") if data.get("kind") == KIND_V2 else PLAIN


def part_files(part: str, encoding: str = PLAIN) -> list[str]:
    """File names of one packed part, in manifest order."""
    return [f"{part}.{PACKED_SUFFIX if suffix == 'seq' and encoding == PACKED else suffix}" for suffix in SUFFIXES]


class _Part:
    """mmap views of one packed part (plain or 13-bit residues, by its files)."""
    def __init__(self, folder: Path, part: str):
        plain, packed = (folder / f"{part}.seq").exists(), (folder / f"{part}.{PACKED_SUFFIX}").exists()
        if plain == packed:
            raise MemReplayError("A packed part needs exactly one residue file (.seq or .r13)")
        self.encoding = PLAIN if plain else PACKED
        self.maps = {}
        for suffix, name in zip(SUFFIXES, part_files(part, self.encoding)):
            path = folder / name
            with path.open("rb") as stream:
                self.maps[suffix] = (mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ)
                                     if path.stat().st_size else b"")
        self.names = self.maps["names"]
        self.off, self.ord, self.tax, self.noff = (memoryview(self.maps[s]).cast("Q") for s in ("off", "ord", "tax", "noff"))
        self.records = len(self.ord)
        if len(self.off) != self.records + 1 or len(self.tax) != self.records or len(self.noff) != self.records + 1:
            raise MemReplayError("Packed part arrays disagree")
        if self.encoding == PLAIN:
            self.seq = self.maps["seq"]
        else:
            try:
                self.seq = codec.PackedLetters(self.maps["seq"], self.off[self.records])
            except ValueError as error:
                raise MemReplayError(str(error)) from error

    def check(self, local: int) -> None:
        if not 0 <= local < self.records:
            raise MemReplayError("Local record ordinal outside its packed part")


@dataclass(frozen=True)
class PackedReference:
    path: Path              # manifest.json of the packed folder
    sha256: str
    parts: tuple[str, ...]
    records: int
    limits: ReplayLimits

    @property
    def folder(self) -> Path:
        return self.path.parent

    def _manifest(self) -> dict:
        cache = self.__dict__.setdefault("_cache", {})
        if "manifest" not in cache:
            cache["manifest"] = json.loads(self.path.read_text(encoding="utf-8"))
        return cache["manifest"]

    def _part(self, part: str) -> _Part:
        cache = self.__dict__.setdefault("_cache", {})
        if ("part", part) not in cache:
            if part not in self.parts:
                raise MemReplayError("Unknown packed part")
            cache[("part", part)] = _Part(self.folder, part)
        return cache[("part", part)]

    def taxonomy(self) -> sqlite3.Connection:
        """Read-only connection to the packed taxonomy (node → parent)."""
        return sqlite3.connect(f"{(self.folder / 'taxonomy.sqlite').as_uri()}?mode=ro", uri=True)

    def files(self) -> list[Path]:
        """What `verify` reads."""
        return [self.path, *self._pinned_files()[0]]

    def verify(self, check_cancelled: Callable[[], None] | None = None) -> None:
        check = check_cancelled or _noop
        if _hash(self.path, check) != self.sha256:
            raise MemReplayError("Packed protein reference changed")
        paths, pins = self._pinned_files()
        # pages dropped: the first hash of a large pack would stay in the page cache
        for pin, digest in zip(pins, hash_files(paths, drop_cache=True, check=check)):
            if digest != pin["sha256"]:
                raise MemReplayError("Pinned packed reference file changed: " + pin["path"])

    def _pinned_files(self) -> tuple[list[Path], list[dict]]:
        """Every file the manifest names, and its pin."""
        cache = self.__dict__.setdefault("_cache", {})
        if "pinned files" not in cache:
            manifest = self._manifest()
            pins, paths = manifest["source_files"] + manifest["files"], []
            for pin in pins:
                path = Path(pin["path"])
                if not path.is_absolute():  # names inside the folder (database packs, caches)
                    if path.name != pin["path"] or path.name in {"", ".", ".."}:
                        raise MemReplayError("Packed reference file outside its folder")
                    path = self.folder / path
                paths.append(path)
            cache["pinned files"] = paths, pins
        return cache["pinned files"]

    # --- per part and per record facts ---------------------------------------------
    def part_counts(self, part: str) -> tuple[int, int]:
        counts = self._manifest()["parts"][part]
        return counts["records"], counts["residues"]

    @property
    def total_residues(self) -> int:
        return sum(entry["residues"] for entry in self._manifest()["parts"].values())

    def record(self, part: str, local: int) -> tuple[int, str, int, int]:
        """(global ordinal, token, residues, taxid)."""
        view = self._part(part)
        view.check(local)
        token = bytes(view.names[view.noff[local]:view.noff[local + 1] - 1]).decode("ascii")
        return view.ord[local], token, view.off[local + 1] - view.off[local], view.tax[local]

    def text(self, part: str, local: int, position: int, length: int | None = None) -> bytes:
        """Residues of a record from position (to its end, or length residues)."""
        view = self._part(part)
        view.check(local)
        start, end = view.off[local] + position, view.off[local + 1]
        if position < 0 or start > end:
            raise MemReplayError("Position outside its packed record")
        return bytes(view.seq[start:end if length is None else min(end, start + length)])

    def lineage(self, taxid: int) -> list[int]:
        db = sqlite3.connect(f"{(self.folder / 'taxonomy.sqlite').as_uri()}?mode=ro", uri=True)
        try:
            return _lineage(db, taxid, self.limits.max_taxonomy_depth)
        finally:
            db.close()


def cached_packed_reference(part_fastas: Mapping[str, str | Path], record_ledger: str | Path,
                            taxonomy: str | Path, cache_root: str | Path, *,
                            limits: ReplayLimits = ReplayLimits(),
                            check_cancelled: Callable[[], None] | None = None) -> PackedReference:
    """One packed reference per exact source set, shared by every Greedy job.

    The folder name is the SHA-256 of the source hashes (parts, ledger, taxonomy),
    the builder profile and the limits, so other database files never reuse it. The
    manifest is written last: a folder without one (an interrupted build) and a
    folder that fails verify() are kept aside under a new name and built again.
    """
    check = check_cancelled or _noop
    sources = {"kind": "metapool-packed-protein-reference-v1", "builder_profile": BUILDER_PROFILE,
               "limits": sorted(limits.__dict__.items()),
               "parts": {part: _hash(Path(path).resolve(), check) for part, path in part_fastas.items()},
               "ledger": _hash(Path(record_ledger).resolve(), check),
               "taxonomy": _hash(Path(taxonomy).resolve(), check)}
    key = hashlib.sha256(json.dumps(sources, sort_keys=True).encode("utf-8")).hexdigest()
    root = Path(cache_root).resolve()
    folder = root / key[:32]
    manifest = folder / "manifest.json"
    seen = folder_id(folder)
    if seen is not None:  # looked for first: it is published whole (as in taxonomy_cache.cached_taxonomy)
        # No manifest, an empty or cut one, a missing file or a copy of the database that
        # was moved: the cache is built again, never a permanent failure.
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or set(data["parts"]) != set(part_fastas):
                raise MemReplayError("Cached packed reference has other parts")
            asked = sorted([*sources["parts"].values(), sources["ledger"], sources["taxonomy"]])
            if sorted(pin["sha256"] for pin in data["source_files"]) != asked:      # another database's, put here by hand
                raise MemReplayError("Cached packed reference was made from other files")
            reference = PackedReference(manifest, _hash(manifest, check), tuple(part_fastas), data["records"], limits)
            reference.verify(check)
            return reference
        except (MemReplayError, OSError, ValueError, KeyError, TypeError):
            pass
        if not set_aside(folder, seen):
            return cached_packed_reference(part_fastas, record_ledger, taxonomy, cache_root, limits=limits,
                                           check_cancelled=check_cancelled)
    root.mkdir(parents=True, exist_ok=True)
    # Built under a private name and published whole (its manifest names files
    # relative to the folder): a concurrent job never sees, sets aside or writes
    # into a pack that is still being built.
    staging = root / f".{folder.name}.partial-{uuid.uuid4().hex[:8]}"
    try:
        prepare_packed_reference(part_fastas, record_ledger, taxonomy, staging, limits=limits,
                                 check_cancelled=check_cancelled)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    try:
        os.replace(staging, folder)
    except OSError:
        if not manifest.exists():  # another job published it first
            raise
        shutil.rmtree(staging)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    return PackedReference(manifest, _hash(manifest, check), tuple(part_fastas), data["records"], limits)


def taxonomy_kaiju_reads(nodes: str | Path, check: Callable[[], None] | None = None,
                         limits: ReplayLimits = ReplayLimits()) -> None:
    """Refuse a nodes.dmp whose rows Kaiju does not all read. It takes the digits at the very beginning of a row as the
    taxon and passes over a row that begins otherwise (util.cpp parseNodesDmp), so with such a row its tree is another
    one than the one every reader here takes, and a common ancestor can be another taxon. Read once before a search:
    the merging tools read nodes.dmp themselves, as this file's readers do."""
    at, rest, check = 0, b"", check or _noop
    with open(nodes, "rb") as stream:
        while block := stream.read(1 << 22):
            check()
            rows = (rest + block).split(b"\n")
            rest = rows.pop()
            if len(rest) > limits.max_line_bytes:
                raise MemReplayError(f"{nodes}:{at + 1}: line exceeds the supported bound")
            for row in rows:
                at += 1
                if row.strip() and not row[:1].isdigit():
                    raise MemReplayError(f"Invalid taxonomy at line {at}: Kaiju passes over a row whose number "
                                         "does not stand at its beginning")
    if rest.strip() and not rest[:1].isdigit():
        raise MemReplayError(f"Invalid taxonomy at line {at + 1}: Kaiju passes over a row whose number "
                             "does not stand at its beginning")


def _taxonomy_db(nodes: Path, path: Path, limits: ReplayLimits, check: Callable[[], None]) -> sqlite3.Connection:
    """node → parent of a connected taxonomy; the caller closes the connection."""
    db = _connect(path)
    try:
        db.execute("CREATE TABLE parents(node INTEGER PRIMARY KEY,parent INTEGER NOT NULL)")
        def parents():
            for number, raw in _lines(nodes, limits.max_line_bytes):
                if number % 65536 == 0:
                    check()
                try:
                    fields = raw.decode("utf-8").split("|", 2)
                    if not raw[:1].isdigit():
                        raise ValueError("Kaiju passes over a row whose number does not stand at its beginning")
                    yield (_integer(fields[0].strip(), "taxonomy node", minimum=1),
                           _integer(fields[1].strip(), "taxonomy node", minimum=1))
                except (ValueError, IndexError) as error:
                    raise MemReplayError(f"Invalid taxonomy at line {number}: {error}") from error
        try:
            db.executemany("INSERT INTO parents VALUES (?,?)", parents())
        except sqlite3.IntegrityError as error:
            raise MemReplayError(f"Invalid taxonomy: {error}") from error
        if db.execute("SELECT parent FROM parents WHERE node=1").fetchone() != (1,) or db.execute(
                "SELECT 1 FROM parents p LEFT JOIN parents q ON p.parent=q.node WHERE q.node IS NULL LIMIT 1").fetchone():
            raise MemReplayError("Pinned taxonomy has a missing parent/root")
        db.commit()
    except BaseException:
        db.close()
        raise
    return db


class _Append:
    """Appends to a file, opened only while writing (PackWriter's descriptor rule)."""
    def __init__(self, path: Path):
        self.path = path

    def write(self, data: bytes) -> None:
        if data:
            with self.path.open("ab") as stream:
                stream.write(data)


class PackWriter:
    """The database's own packed proteins, written while the builder distributes
    whole records (one pass over the prepared FASTA, no ledger re-read).

    A record outside the 20 canonical amino acids (any case; Greedy and MEM v2
    order suffixes by these letters) stops the pack: the builder then keeps the
    part FASTA files and the ledger as before, and jobs check them as before.
    """
    FLUSH_BYTES = 256 * 1024  # per part buffer; up to 256 parts stay within ~64 MiB

    def __init__(self, folder: str | Path, parts: list[str], encoding: str = PLAIN):
        if encoding not in (PLAIN, PACKED):
            raise ValueError("Unknown residue encoding: " + str(encoding))
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=False)
        self.parts = list(parts)
        self.encoding = encoding
        self.supported = True
        self.closed = False
        self.records = self.max_residues = self.max_record_bytes = 0
        self.taxa: set[int] = set()
        self.counts = {part: {"records": 0, "residues": 0, "names": 0} for part in self.parts}
        # Buffered appends: at most one file is open at a time, whatever the part
        # count (six files per part would exceed common descriptor limits).
        self.buffers = {part: {suffix: bytearray() for suffix in SUFFIXES} for part in self.parts}
        self.paths = {part: dict(zip(SUFFIXES, (self.folder / name for name in part_files(part, encoding))))
                      for part in self.parts}
        # 13-bit residues: whole 24-letter chunks are appended, the rest waits
        self.encoders = ({part: codec.Encoder(_Append(self.paths[part]["seq"])) for part in self.parts}
                         if encoding == PACKED else {})
        for part in self.parts:
            for path in self.paths[part].values():
                path.write_bytes(b"")
            self.buffers[part]["off"] += bytes(8)
            self.buffers[part]["noff"] += bytes(8)

    def add(self, part: str, ordinal: int, token: str, taxid: int, raw: bytes, residues: int) -> None:
        """One whole prepared record (header line and sequence lines, as checked by
        prepared_records) with its 1-based global ordinal."""
        if not self.supported:
            return
        sequence = raw[raw.index(b"\n") + 1:].translate(None, _BLANKS).upper()
        if sequence.translate(None, _AMINO_BYTES) or len(sequence) != residues:
            self.abandon()
            return
        counts, buffers = self.counts[part], self.buffers[part]
        name = token.encode("ascii") + b"\n"
        counts["records"] += 1
        counts["residues"] += residues
        counts["names"] += len(name)
        buffers["seq"] += sequence
        buffers["names"] += name
        buffers["off"] += counts["residues"].to_bytes(8, "little")
        buffers["noff"] += counts["names"].to_bytes(8, "little")
        buffers["ord"] += ordinal.to_bytes(8, "little")
        buffers["tax"] += taxid.to_bytes(8, "little")
        self.records += 1
        self.taxa.add(taxid)
        self.max_residues = max(self.max_residues, residues)
        self.max_record_bytes = max(self.max_record_bytes, len(raw))
        if len(buffers["seq"]) + len(buffers["names"]) >= self.FLUSH_BYTES:
            self._flush(part)

    def extend(self, part: str, records: int, residues: int, names_bytes: int, *, seq: bytes, names: bytes,
               off: bytes, noff: bytes, ord: bytes, tax: bytes) -> None:
        """Many records of one part at once, continuing its files exactly as add()
        would have written them (manager's canonical split: the arrays are uint64
        LE, off/noff the running totals of this part after each record)."""
        if not self.supported:
            return
        counts, buffers = self.counts[part], self.buffers[part]
        counts["records"] += records
        counts["residues"] += residues
        counts["names"] += names_bytes
        for suffix, data in (("seq", seq), ("names", names), ("off", off), ("noff", noff), ("ord", ord), ("tax", tax)):
            buffers[suffix] += data
        self.records += records
        self._flush(part)

    def _flush(self, part: str) -> None:
        for suffix, buffer in self.buffers[part].items():
            if buffer:
                if suffix == "seq" and self.encoders:
                    self.encoders[part].write(buffer)
                else:
                    with self.paths[part][suffix].open("ab") as stream:
                        stream.write(buffer)
                buffer.clear()

    def _close(self) -> None:
        """Flushes every part once: a second call (split_prepared's finally after
        finish, or after a failed flush) changes nothing and hides no error."""
        if self.supported and not self.closed:
            self.closed = True
            for part in self.parts:
                self._flush(part)
                if self.encoders:
                    self.encoders[part].close()  # last groups and padding, once

    def adopt_native(self, facts: dict, taxa: list[int]) -> None:
        """Take the part files that `mppack split` wrote into this folder (database/native_pack.py): only the
        totals are taken and nothing more is appended; finish() then writes the taxonomy and the manifest as after
        add() or extend()."""
        if self.encoding != PACKED or not self.supported:
            raise ValueError("mppack writes 13-bit residues into a pack still being written")
        self.buffers = {part: {suffix: bytearray() for suffix in SUFFIXES} for part in self.parts}
        self.encoders = {}  # mppack wrote the last groups and the padding of every part
        self.records = facts["records"]
        self.max_residues, self.max_record_bytes = facts["max_residues"], facts["max_record_bytes"]
        self.taxa = set(taxa)
        for part, entry in zip(self.parts, facts["parts"], strict=True):
            if entry["id"] != part:
                raise ValueError("mppack wrote other parts")
            self.counts[part] = {"records": entry["record_count"], "residues": entry["protein_residues"],
                                 "names": entry["names_bytes"]}

    def abandon(self) -> None:
        self.supported = False
        self.buffers = {}
        for path in self.folder.iterdir():
            path.unlink()
        self.folder.rmdir()

    def finish(self, nodes: str | Path, check_cancelled: Callable[[], None] | None = None,
               limits: ReplayLimits = ReplayLimits()) -> dict | None:
        """Write taxonomy.sqlite and manifest.json; None when the pack was abandoned."""
        if not self.supported:
            return None
        check = check_cancelled or _noop
        self._close()
        try:
            if any(not counts["records"] for counts in self.counts.values()):
                raise MemReplayError("Each part must contain at least one complete protein")
            db = _taxonomy_db(Path(nodes), self.folder / "taxonomy.sqlite", limits, check)
            depth = 0
            try:
                for taxid in sorted(self.taxa):
                    check()
                    depth = max(depth, len(_lineage(db, taxid, limits.max_taxonomy_depth)))
            finally:
                db.close()
        except MemReplayError:
            # A taxonomy the replay cannot read must not fail the database build:
            # keep the previous layout, whose jobs report the same error.
            self.abandon()
            return None
        # hashed several at once (hundreds of GB for a large database); the order of
        # the manifest is the one of a file-by-file pass
        listed = [name for part in self.parts for name in part_files(part, self.encoding)] + ["taxonomy.sqlite"]
        digests = parallel_files(lambda path: _hash(path, check), [self.folder / name for name in listed])
        files = [{"path": name, "sha256": digest} for name, digest in zip(listed, digests)]
        manifest = {"schema_version": 1, "kind": KIND if self.encoding == PLAIN else KIND_V2, "embedded": True,
                    **({} if self.encoding == PLAIN else {"residue_encoding": PACKED}),
                    "builder_profile": BUILDER_PROFILE, "records": self.records,
                    "parts": {part: {"records": c["records"], "residues": c["residues"]} for part, c in self.counts.items()},
                    "max_protein_residues": self.max_residues, "max_record_bytes": self.max_record_bytes,
                    "max_taxonomy_depth": depth, "source_files": [], "files": files}
        path = self.folder / "manifest.json"
        path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        return manifest


def database_packed_reference(manifest: str | Path, sha256: str, parts: tuple[str, ...], *,
                              limits: ReplayLimits = ReplayLimits(),
                              check_cancelled: Callable[[], None] | None = None) -> PackedReference:
    """The pack a database carries (PackWriter), pinned by the database manifest."""
    path = Path(manifest).resolve()
    data = json.loads(path.read_text(encoding="utf-8"))
    encoding = {KIND: PLAIN, KIND_V2: data.get("residue_encoding")}.get(data.get("kind"))
    if (data.get("schema_version") != 1 or encoding not in (PLAIN, PACKED) or data.get("embedded") is not True
            or data.get("builder_profile") != BUILDER_PROFILE):
        raise MemReplayError("Unsupported packed proteins in this database")
    expected = {name for part in parts for name in part_files(part, encoding)} | {"taxonomy.sqlite"}
    listed = [pin.get("path") for pin in data.get("files", [])]
    if len(listed) != len(expected) or set(listed) != expected or data.get("source_files"):
        raise MemReplayError("Packed proteins list other files than their encoding needs")
    if list(data["parts"]) != list(parts):
        raise MemReplayError("Packed proteins do not list exactly the database parts")
    # The same bounds a cached pack applies while reading FASTA records: a job is
    # rejected, no protein is skipped.
    if (data["max_protein_residues"] > limits.max_protein_residues
            or data["max_record_bytes"] > limits.max_record_bytes
            or data["max_taxonomy_depth"] > limits.max_taxonomy_depth):
        raise MemReplayError("A protein or lineage of this database exceeds the supported replay bounds")
    reference = PackedReference(path, sha256, tuple(parts), data["records"], limits)
    reference.verify(check_cancelled)
    return reference


def prepare_packed_reference(part_fastas: Mapping[str, str | Path], record_ledger: str | Path,
                             taxonomy: str | Path, folder: str | Path, *,
                             builder_profile: str = BUILDER_PROFILE, limits: ReplayLimits = ReplayLimits(),
                             check_cancelled: Callable[[], None] | None = None) -> PackedReference:
    if builder_profile != BUILDER_PROFILE:
        raise MemReplayError("Unsupported builder profile; mkbwt reverse terminator sorting is not replayed")
    if not part_fastas or len(part_fastas) > 256 or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", p) for p in part_fastas):
        raise MemReplayError("Expected 1–256 distinct supported part IDs")
    check = check_cancelled or _noop
    folder = Path(folder).resolve()
    folder.mkdir(parents=True, exist_ok=False)
    ledger, nodes = Path(record_ledger).resolve(), Path(taxonomy).resolve()
    fastas = {part: Path(path).resolve() for part, path in part_fastas.items()}
    pins = [{"path": str(path), "sha256": _hash(path, check)} for path in [ledger, nodes, *fastas.values()]]

    db = _taxonomy_db(nodes, folder / "taxonomy.sqlite", limits, check)
    try:
        # Ledger rows per part, in local order (file order of each part).
        rows = {part: {} for part in fastas}
        count = 0
        for number, raw in _lines(ledger, limits.max_line_bytes):
            check()
            row = json.loads(raw)
            ordinal = _integer(row["ordinal"], "global record ordinal", minimum=1)
            if ordinal != number or row["part_id"] not in fastas:
                raise MemReplayError("Ledger must contain contiguous global ordinals and exactly the selected parts")
            part = row["part_id"]
            local = _integer(row.get("local_ordinal", len(rows[part])), "local record ordinal")
            token, raw_sha = row["header"], row["record_sha256"]
            if not isinstance(token, str) or not re.fullmatch(r"[^\s]+_[0-9]+", token) or len(token.encode("ascii")) > 255:
                raise MemReplayError("Invalid ledger protein token")
            taxid = _integer(row["taxid"], "ledger taxid", minimum=1)
            residues = _integer(row["residues"], "protein length", minimum=1)
            if residues > limits.max_protein_residues or taxid != int(token.rsplit("_", 1)[1]):
                raise MemReplayError("Ledger token/length/taxid is inconsistent or unsupported")
            if not re.fullmatch(r"[0-9a-f]{64}", raw_sha):
                raise MemReplayError("Ledger requires a raw whole-record SHA-256")
            if local in rows[part]:
                raise MemReplayError("Ledger repeats a global/local record ordinal")
            rows[part][local] = (ordinal, token, taxid, residues, raw_sha)
            count += 1
        if not count or any(not value for value in rows.values()):
            raise MemReplayError("Each selected part must contain at least one complete protein")

        manifest_parts, files, taxa = {}, [], set()
        for part, path in fastas.items():
            offsets, ordinals, taxids, name_offsets = array("Q", [0]), array("Q"), array("Q"), array("Q", [0])
            local_count = residues_total = names_total = 0
            with (folder / f"{part}.seq").open("wb") as seq, (folder / f"{part}.names").open("wb") as names:
                for local, (token, sequence, raw_sha) in enumerate(_records(path, limits)):
                    check()
                    expected = rows[part].get(local)
                    actual = token, int(token.rsplit("_", 1)[1]), len(sequence), raw_sha
                    if expected is None or expected[1:] != actual:
                        raise MemReplayError(f"{part}: part FASTA differs from its exact ordinal/raw-record ledger")
                    if ordinals and expected[0] <= ordinals[-1]:    # the matches of a part are read in this order, page by page
                        raise MemReplayError(f"{part}: its proteins stand in another order than in the whole database")
                    seq.write(sequence.encode("ascii"))
                    names.write(token.encode("ascii") + b"\n")
                    residues_total += len(sequence)
                    names_total += len(token) + 1
                    offsets.append(residues_total)
                    name_offsets.append(names_total)
                    ordinals.append(expected[0])
                    taxids.append(expected[2])
                    taxa.add(expected[2])
                    local_count += 1
            if local_count != len(rows[part]):
                raise MemReplayError(f"{part}: prepared record multiplicity differs from ledger")
            for suffix, values in (("off", offsets), ("ord", ordinals), ("tax", taxids), ("noff", name_offsets)):
                if values.itemsize != 8:
                    raise MemReplayError("Unsupported platform word size")
                (folder / f"{part}.{suffix}").write_bytes(values.tobytes())
            manifest_parts[part] = {"records": local_count, "residues": residues_total}
            files += [{"path": f"{part}.{suffix}", "sha256": _hash(folder / f"{part}.{suffix}", check)}
                      for suffix in SUFFIXES]
        for taxid in sorted(taxa):
            check()
            _lineage(db, taxid, limits.max_taxonomy_depth)
    finally:
        db.close()
    files.append({"path": "taxonomy.sqlite", "sha256": _hash(folder / "taxonomy.sqlite", check)})
    for pin in pins:
        if _hash(Path(pin["path"]), check) != pin["sha256"]:
            raise MemReplayError("Prepared source changed during reference preparation")
    manifest = {"schema_version": 1, "kind": "metapool-packed-protein-reference-v1",
                "builder_profile": builder_profile, "records": count, "parts": manifest_parts,
                "source_files": pins, "files": files}
    path = folder / "manifest.json"
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return PackedReference(path, _hash(path, check), tuple(fastas), count, limits)


# --- the disk-saving build (database/lean_build.py) ------------------------------
_WRITE_BYTES = 8 << 20


def _records_out(view: "_Part", locals_, stream, digest) -> tuple[int, int]:
    """Write records '>token\nSEQUENCE\n' of a packed part; (records, bytes)."""
    buffer, written, count = bytearray(), 0, 0
    names, seq, noff, off = view.names, codec.SequentialReader(view.seq), view.noff, view.off
    for local in locals_:
        buffer += b">"
        buffer += names[noff[local]:noff[local + 1]]
        buffer += seq(off[local], off[local + 1])
        buffer += b"\n"
        count += 1
        if len(buffer) >= _WRITE_BYTES:
            digest.update(buffer)
            stream.write(buffer)
            written += len(buffer)
            buffer.clear()
    digest.update(buffer)
    stream.write(buffer)
    return count, written + len(buffer)


def write_part_fasta(folder: str | Path, part: str, target: str | Path) -> dict:
    """The part FASTA of a split without part files, written again from its pack.

    Byte for byte the file the split would have written when every record was
    canonical (manager.canonical_record); the caller compares the digest with
    the part's prepared_sha256 before indexing it."""
    view = _Part(Path(folder), part)
    digest = hashlib.sha256()
    with Path(target).open("wb") as stream:
        records, size = _records_out(view, range(view.records), stream, digest)
    return {"sha256": digest.hexdigest(), "records": records, "bytes": size}


def restore_prepared_fasta(folder: str | Path, parts: list[str], target: str | Path,
                           check_cancelled: Callable[[], None] | None = None) -> dict:
    """The whole prepared FASTA of a split without part files, from its pack.

    Each part keeps its records in file order with their global ordinals: at each
    ordinal the record is the next one of the part whose next ordinal it is (for any partition rule). Every global
    ordinal is checked on the way."""
    check = check_cancelled or _noop
    views = [_Part(Path(folder), part) for part in parts]
    readers = [codec.SequentialReader(view.seq) for view in views]
    cursors = [0] * len(views)
    digest = hashlib.sha256()
    ordinal = written = part = 0
    buffer = bytearray()
    remaining = sum(view.records for view in views)
    with Path(target).open("wb") as stream:
        while remaining:
            ordinal += 1
            if not (cursors[part] < views[part].records and views[part].ord[cursors[part]] == ordinal):
                part = next((i for i, view in enumerate(views)
                             if cursors[i] < view.records and view.ord[cursors[i]] == ordinal), None)
                if part is None:
                    raise MemReplayError(f"Packed proteins are not in the split order at record {ordinal}")
            view, local = views[part], cursors[part]
            buffer += b">"
            buffer += view.names[view.noff[local]:view.noff[local + 1]]
            buffer += readers[part](view.off[local], view.off[local + 1])
            buffer += b"\n"
            cursors[part] += 1
            remaining -= 1
            if len(buffer) >= _WRITE_BYTES:
                check()
                digest.update(buffer)
                stream.write(buffer)
                written += len(buffer)
                buffer.clear()
        digest.update(buffer)
        stream.write(buffer)
    return {"sha256": digest.hexdigest(), "records": ordinal, "bytes": written + len(buffer)}
