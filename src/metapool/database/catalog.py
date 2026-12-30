from dataclasses import dataclass
import json
from pathlib import Path
import re

from metapool.engines.kaiju.registry import EngineError, EnginePin, contained_path, hash_files, sha256_file
from metapool.kaiju_pins import INDEX_FORMAT, VERSION
from .format import bwt_length, end_of_bwt_refusal, fmi_header, kaiju_end_of_bwt_error


@dataclass(frozen=True)
class DatabasePart:
    part_id: str
    index: Path
    sha256: str


@dataclass(frozen=True)
class DatabasePin:
    db_id: str
    index_format: str
    taxonomy: Path
    taxonomy_sha256: str
    parts: tuple[DatabasePart, ...]
    required_patchset: str | None
    manifest: Path
    manifest_sha256: str
    names: Path | None = None
    names_sha256: str | None = None
    replay_sources: tuple[tuple[Path, str], ...] = ()
    # The database's own packed proteins (manifest.json; also its only replay
    # source). Its data files are hashed when a job opens the pack.
    protein_pack: Path | None = None

    def files(self) -> list[Path]:
        """What `verify` reads."""
        return [self.manifest, self.taxonomy, *([self.names] if self.names is not None else []),
                *(part.index for part in self.parts), *(path for path, _ in self.replay_sources)]

    def verify(self, engine: EnginePin, *, contents: bool = True, check=None) -> None:
        """contents=False: the manifest and taxonomy, and that every part is present;
        for listing a catalogue, which cannot read hundreds of GB of indexes.
        check() raises to stop the hashing (Stop during a first check of hours)."""
        engine.require(index_format=self.index_format, required_patchset=self.required_patchset)
        if sha256_file(self.manifest) != self.manifest_sha256:
            raise EngineError("Pinned database manifest changed")
        if sha256_file(self.taxonomy) != self.taxonomy_sha256:
            raise EngineError("Pinned taxonomy changed")
        if self.names is not None and sha256_file(self.names) != self.names_sha256:
            raise EngineError("Pinned taxonomy names changed")
        if not contents:
            if any(not part.index.is_file() for part in self.parts):
                raise EngineError("Missing database part")
            return
        # pages dropped: the first hash of hundreds of GB would stay in the page cache
        digests = hash_files([part.index for part in self.parts] + [path for path, _ in self.replay_sources],
                             drop_cache=True, check=check)
        for part, digest in zip(self.parts, digests):
            if digest != part.sha256:
                raise EngineError(f"Missing/modified database part {part.part_id}")
        for (_, expected), digest in zip(self.replay_sources, digests[len(self.parts):]):
            if digest != expected:
                raise EngineError("Pinned prepared protein source or ordinal ledger changed")


class DatabaseCatalog:
    @staticmethod
    def pin(package: str | Path, engine: EnginePin, *, contents: bool = True, check=None,
            allow_kaiju_end_of_bwt: bool = False) -> DatabasePin:
        """A database admitted for analysis. A part whose Kaiju index has a BWT length in the window of
        format.kaiju_end_of_bwt_error is refused; allow_kaiju_end_of_bwt only for diagnosing such a database
        (scripts/check_last_letter.py), never for a job."""
        root = Path(package).resolve()
        manifest_path = root / "database.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if manifest.get("schema_version") != 1 or manifest.get("ready") is not True:
                raise EngineError("Database is not a complete supported package")
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", manifest["db_id"]):
                raise EngineError("Invalid database ID")
            parts = tuple(DatabasePart(p["id"], contained_path(root, p["index"]), p["sha256"])
                          for p in manifest["parts"])
            if not parts or len({part.part_id for part in parts}) != len(parts):
                raise EngineError("Database parts must be nonempty and unique")
            if len({part.index for part in parts}) != len(parts):
                raise EngineError("Different database parts must have distinct index files")
            if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", part.part_id) or
                   not re.fullmatch(r"[0-9a-f]{64}", part.sha256) for part in parts):
                raise EngineError("Invalid database part ID or hash")
            taxonomy, names = manifest["taxonomy"], manifest.get("names")
            replay_sources = []
            source_specs = [(p.get("prepared"), p.get("prepared_sha256"))
                            for p in manifest["parts"]]
            record_ledger = manifest.get("record_ledger")
            if record_ledger is not None or any(path or digest for path, digest in source_specs):
                if record_ledger is None or not all(path and digest for path, digest in source_specs):
                    raise EngineError("Replay sources require all prepared parts and an ordinal ledger")
                source_specs.append((record_ledger["path"], record_ledger["sha256"]))
                for path, digest in source_specs:
                    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                        raise EngineError("Invalid replay source hash")
                    replay_sources.append((contained_path(root, path), digest))
            protein_pack = manifest.get("protein_pack")
            if protein_pack is not None:
                if replay_sources:
                    raise EngineError("A database has either packed proteins or prepared parts with a ledger")
                if not isinstance(protein_pack["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", protein_pack["sha256"]):
                    raise EngineError("Invalid packed proteins hash")
                replay_sources.append((contained_path(root, protein_pack["path"]), protein_pack["sha256"]))
            for spec in (taxonomy, names):
                if spec is not None and not re.fullmatch(r"[0-9a-f]{64}", spec["sha256"]):
                    raise EngineError("Invalid taxonomy artifact hash")
            for field in ("protein_residues", "record_count"):
                if field in manifest:
                    total = manifest[field]
                    if isinstance(total, bool) or not isinstance(total, int) or total < 1:
                        raise EngineError(f"Invalid database {field}")
                    if all(field in part for part in manifest["parts"]):
                        counts = [part[field] for part in manifest["parts"]]
                        if any(isinstance(n, bool) or not isinstance(n, int) or n < 1 for n in counts) or sum(counts) != total:
                            raise EngineError(f"Database parts do not sum to full {field}")
            if manifest["index_format"] == INDEX_FORMAT:
                actual_totals = {"protein_residues": 0, "record_count": 0}
                for part, metadata in zip(parts, manifest["parts"]):
                    actual = fmi_header(part.index, manifest["index_format"])
                    length = bwt_length(actual["record_count"], actual["protein_residues"])
                    # Kaiju 1.10.3 miscounts letters at the end of a BWT of such a length
                    if kaiju_end_of_bwt_error(length) and not allow_kaiju_end_of_bwt:
                        raise EngineError(end_of_bwt_refusal(part.part_id, length))
                    for field, value in actual.items():
                        actual_totals[field] += value
                        if field in metadata and metadata[field] != value:
                            raise EngineError(f"Database part {part.part_id} {field} differs from FMI header")
                for field, value in actual_totals.items():
                    if field in manifest and manifest[field] != value:
                        raise EngineError(f"Database full {field} differs from FMI headers")
            elif engine.version == VERSION and not allow_kaiju_end_of_bwt:
                # a Kaiju 1.10.3 database whose index MetaPool cannot read (another format
                # label, in its manifest and its engine's) would reach a monolithic job unchecked for the window
                raise EngineError(f"Database index format {manifest['index_format']!r} is not the audited Kaiju "
                                  f"{VERSION} index ({INDEX_FORMAT}), so its parts cannot be checked for the BWT "
                                  "lengths where Kaiju counts the last letter wrongly (docs/kaiju_last_letter_bug.md)")
            result = DatabasePin(manifest["db_id"], manifest["index_format"],
                                 contained_path(root, taxonomy["path"]), taxonomy["sha256"],
                                 parts, manifest.get("required_patchset"), manifest_path,
                                 sha256_file(manifest_path),
                                 contained_path(root, names["path"]) if names else None,
                                 names["sha256"] if names else None,
                                 tuple(replay_sources),
                                 replay_sources[0][0] if protein_pack is not None else None)
            result.verify(engine, contents=contents, check=check)
            return result
        except (KeyError, TypeError, OSError, ValueError) as error:
            if isinstance(error, EngineError):
                raise
            raise EngineError(f"Cannot validate database package: {error}") from error
