"""Indexed copy of a pinned nodes.dmp + names.dmp pair, built once and shared.

Every report needs the lineages and scientific names of its observed taxa
only. Parsing the full NCBI dumps (~2.7 M nodes, ~4 M names) took ~45 s per
report; here they are parsed once per exact file pair into one SQLite file:

    nodes(taxid PRIMARY KEY, parent, rank, line)
    names(taxid PRIMARY KEY, first, last)   -- scientific names only
    meta(key PRIMARY KEY, value)            -- tree_error: Taxonomy's whole-tree check, once

``first`` is the name Kaiju's programs keep (unordered_map::emplace), and the
one every table here shows; ``last`` is the last one of a taxid that has
several, which NCBI's files never have. The folder name is the SHA-256 of both inputs' hashes, so other dumps
never reuse it; the database is pinned by its own SHA-256 in a manifest that
is written last. A file that fails its pin is set aside and built again.
Validation and error messages are those of build_report / ranks.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
from typing import Callable
import uuid

from metapool.core.files import folder_id, set_aside
from metapool.engines.kaiju.registry import sha256_file

SCHEMA = "metapool-taxonomy-cache-v2"


class TaxonomyCacheError(ValueError):
    """Same message as the uncached report path; kind tells which error class."""
    def __init__(self, message: str, kind: str):
        super().__init__(message)
        self.kind = kind  # "names" (ReportError) or "nodes" (TaxonomyTableError)


def _build(nodes: Path, names: Path, target: Path, check: Callable[[], None]) -> None:
    db = sqlite3.connect(target)
    try:
        db.execute("PRAGMA journal_mode=OFF")
        db.execute("PRAGMA synchronous=OFF")
        db.execute("CREATE TABLE names(taxid INTEGER PRIMARY KEY, first TEXT NOT NULL, last TEXT NOT NULL)")
        db.execute("CREATE TABLE nodes(taxid INTEGER PRIMARY KEY, parent INTEGER NOT NULL, rank TEXT NOT NULL, "
                   "line INTEGER NOT NULL)")
        db.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")
        # names.dmp first: build_report reads it before the nodes (error precedence).
        found: dict[int, list[str]] = {}
        with names.open(encoding="utf-8") as stream:
            for number, line in enumerate(stream, 1):
                if number % 65536 == 0:
                    check()
                fields = line.split("|")
                if len(fields) < 4:
                    raise TaxonomyCacheError(f"Malformed names.dmp line {number}", "names")
                if fields[3].strip() != "scientific name":
                    continue
                try:
                    taxid = int(fields[0].strip())
                except ValueError as error:
                    raise TaxonomyCacheError(f"Invalid name taxid at line {number}", "names") from error
                name = fields[1].strip()
                if taxid in found:
                    found[taxid][1] = name
                else:
                    found[taxid] = [name, name]
        db.executemany("INSERT INTO names VALUES (?,?,?)", ((t, f, l) for t, (f, l) in found.items()))
        del found
        batch = []
        try:
            with nodes.open(encoding="utf-8") as stream:
                for number, line in enumerate(stream, 1):
                    if not line.strip():
                        continue
                    fields = line.split("|", 3)
                    try:
                        batch.append((int(fields[0].strip()), int(fields[1].strip()), fields[2].strip(), number))
                        if not "0" <= line[0] <= "9":
                            raise ValueError("Kaiju passes over a row whose number does not stand at its beginning")
                    except (ValueError, IndexError) as error:
                        raise TaxonomyCacheError(f"Malformed nodes.dmp line {number}", "nodes") from error
                    if len(batch) == 65536:
                        check()
                        db.executemany("INSERT INTO nodes VALUES (?,?,?,?)", batch)
                        batch.clear()
            db.executemany("INSERT INTO nodes VALUES (?,?,?,?)", batch)
        except sqlite3.IntegrityError as error:
            raise TaxonomyCacheError("Duplicate taxonomy node in nodes.dmp", "nodes") from error
        # results.taxonomy.Taxonomy's whole-tree check (root, every parent present),
        # reported for the first offending node in file order.
        tree_error = None
        if db.execute("SELECT parent FROM nodes WHERE taxid=1").fetchone() != (1,):
            tree_error = "Taxonomy must contain root 1 -> 1"
        else:
            row = db.execute("SELECT p.taxid FROM nodes p LEFT JOIN nodes q ON p.parent=q.taxid "
                             "WHERE q.taxid IS NULL OR p.taxid<1 ORDER BY p.line LIMIT 1").fetchone()
            if row is not None:
                tree_error = f"Missing/invalid taxonomy parent for {row[0]}"
        db.execute("INSERT INTO meta VALUES ('tree_error',?)", (tree_error,))
        db.commit()
    finally:
        db.close()


def cached_taxonomy(nodes: str | Path, names: str | Path, cache_root: str | Path,
                    check: Callable[[], None] | None = None) -> Path:
    """Path of the indexed taxonomy for exactly these nodes.dmp and names.dmp."""
    check = check or (lambda: None)
    nodes, names = Path(nodes).resolve(), Path(names).resolve()
    sources = {"schema": SCHEMA, "nodes": sha256_file(nodes), "names": sha256_file(names)}
    key = hashlib.sha256(json.dumps(sources, sort_keys=True).encode("utf-8")).hexdigest()
    root = Path(cache_root).resolve()
    folder = root / key[:32]
    database, manifest = folder / "taxonomy.sqlite", folder / "manifest.json"
    seen = folder_id(folder)
    if seen is not None:
        # The folder is looked for, then what is in it: it gets its name whole. With the manifest looked for first, a job that had
        # found none would meet the folder another one, begun with it, had published since, and set it aside while that one reads it.
        try:
            pin = json.loads(manifest.read_text(encoding="utf-8"))
            if pin.get("sources") == sources and sha256_file(database) == pin.get("sha256"):
                return database
        except (OSError, ValueError, AttributeError):
            pass
        if not set_aside(folder, seen):
            return cached_taxonomy(nodes, names, cache_root, check)
    root.mkdir(parents=True, exist_ok=True)
    staging = root / f".{folder.name}.{uuid.uuid4().hex[:8]}.partial"
    staging.mkdir()
    try:
        _build(nodes, names, staging / "taxonomy.sqlite", check)
        if sha256_file(nodes) != sources["nodes"] or sha256_file(names) != sources["names"]:
            raise TaxonomyCacheError("Pinned taxonomy changed while it was indexed", "nodes")
        (staging / "manifest.json").write_text(json.dumps(
            {"schema_version": 1, "kind": SCHEMA, "sources": sources,
             "sha256": sha256_file(staging / "taxonomy.sqlite")}, indent=2) + "\n", encoding="utf-8")
        os.replace(staging, folder)  # another job may have published it first
    except OSError:
        if not manifest.exists():
            raise
    finally:
        if staging.exists():
            for path in staging.iterdir():
                path.unlink()
            staging.rmdir()
    return database
