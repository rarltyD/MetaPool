"""Which analysis methods a database is for: methods.json beside database.json.

Two methods (the window's names):
  whole  «Whole index (Kaiju)»    plain Kaiju over one whole index: a database of
                                   one part (an official Kaiju index, a small base);
  parts  «By parts (MetaPool)»    MEM v2 and Greedy over every part: a database of
                                   several parts with its packed proteins (or the
                                   part FASTA files and ledger of early builds).

methods.json describes one exact database.json (its SHA-256): an outdated or
foreign description is not trusted and is written again. It is not part of the
pinned package (jobs pin database.json and the files it lists), so writing it
never changes a database or a job. Builders write it when they publish; the
Linux worker writes it for databases of earlier versions when it lists them.

Schema 2 adds "built_by" (the Kaiju build that made the indexes, from
database.json "builder") and, next to methods.json, README.txt: the same facts
for a person who opens the folder. Its main point: an index of a database in
parts is only a part of the database; plain kaiju on it searches that part alone
and answers differently from the whole database, without any error. A schema 1
methods.json is written again (with the README) the first time it is read.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile

from metapool.engines.kaiju.registry import sha256_file

FILE = "methods.json"
README = "README.txt"
WHOLE, PARTS = "whole", "parts"
SCHEMA = 2
NAMES = {WHOLE: "Whole index (Kaiju)", PARTS: "By parts (MetaPool)"}


def describe(package: str | Path) -> dict:
    """The description of the database in `package`, from its own files."""
    package = Path(package)
    manifest = package / "database.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    parts = len(data["parts"])
    proteins = "none"
    if data.get("protein_pack"):
        from metapool.results.packed_reference import PLAIN, pack_encoding
        encoding = pack_encoding(package / data["protein_pack"]["path"])
        proteins = "plain" if encoding == PLAIN else "13bit"
    # early builds: part FASTA files and an ordinal ledger (database.json "record_ledger")
    replayable = proteins != "none" or data.get("record_ledger") is not None
    methods = [WHOLE] if parts == 1 else ([PARTS] if replayable else [])
    reasons = {}
    if parts > 1:
        reasons[WHOLE] = "several parts: plain Kaiju needs one whole index"
        if not replayable:
            reasons[PARTS] = "no protein records of the parts (built by an early version of MetaPool): build it again"
    else:
        reasons[PARTS] = "one part: searching it by parts gains nothing; use the whole index"
    builder = data.get("builder") or {}
    # An imported ready Kaiju index (scripts/import_kaiju_index.py) was built elsewhere;
    # its "builder" is the build that checked it.
    imported = (data.get("provenance") or {}).get("kind") == "imported-kaiju-index"
    built_by = {"kaiju_build": builder.get("build_id"), "upstream_commit": builder.get("upstream_commit"),
                "index_format": data.get("index_format"), "imported_kaiju_index": imported}
    return {"schema_version": SCHEMA, "db_id": data["db_id"], "database_json_sha256": sha256_file(manifest),
            "parts": parts, "proteins": proteins, "methods": methods, "not_for": reasons,
            "needs": "MetaPool 1.0+" if proteins == "13bit" else None,
            # small on purpose: the Linux worker sends it in every catalogue entry
            "built_by": built_by}


def readme_text(description: dict, indexes: list[str] | None = None) -> str:
    """README.txt of a database folder: what the database is and what it is not for.
    indexes: the index paths of database.json (kept out of methods.json, which travels
    in the bounded catalogue pages)."""
    db_id, parts = description["db_id"], description["parts"]
    built = description.get("built_by") or {}
    indexes = [path for path in indexes or [] if path]
    lines = [f"MetaPool database {db_id}", ""]
    if description["methods"] == [WHOLE]:
        lines += ["One whole Kaiju index" + (f" ({indexes[0]})" if indexes else "") + ".",
                  f"MetaPool searches it with plain Kaiju: the method «{NAMES[WHOLE]}».",
                  "The index can also be used with kaiju itself (-f <index> -t nodes.dmp), best with the same",
                  "Kaiju version that built it (below)."]
    elif description["methods"] == [PARTS]:
        lines += [f"{parts} parts of ONE protein database, one Kaiju index per part:",
                  *(f"  {path}" for path in indexes),
                  f"Search it with MetaPool, the method «{NAMES[PARTS]}»: MEM and Greedy over every part,",
                  "with the same answer as Kaiju on the whole database.",
                  "",
                  "Do NOT give a single part index to plain kaiju: it would search that part alone, and",
                  "its answers would differ from those of the whole database, without any error message."]
    else:
        lines += [f"{parts} parts, but MetaPool cannot search them: "
                  + "; ".join(description.get("not_for", {}).values()) + "."]
    lines.append("")
    if built.get("imported_kaiju_index"):
        lines.append("A ready Kaiju index made outside MetaPool, imported and checked with the Kaiju build "
                     + str(built.get("kaiju_build") or "unknown") + ".")
    else:
        lines.append("Built with the Kaiju build " + str(built.get("kaiju_build") or "unknown")
                     + (f" (upstream commit {built['upstream_commit']})" if built.get("upstream_commit") else "")
                     + (f", index format {built['index_format']}" if built.get("index_format") else "") + ".")
    if description.get("needs"):
        lines.append(f"Its proteins are stored three letters per 13 bits: {description['needs']} reads them.")
    lines += ["", "Do not edit, move or rename the files here: database.json pins them by SHA-256.",
              "methods.json holds the same facts for programs; both are written again by MetaPool when",
              "they no longer match database.json."]
    return "\n".join(lines) + "\n"


def _replace(package: Path, name: str, text: str) -> None:
    handle, temporary = tempfile.mkstemp(prefix=f".{Path(name).stem}-", suffix=Path(name).suffix, dir=package)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        os.replace(temporary, package / name)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def write(package: str | Path, description: dict | None = None) -> dict:
    """Write README.txt and methods.json (each atomically; methods.json last) and return
    the description."""
    package = Path(package)
    description = description or describe(package)
    data = json.loads((package / "database.json").read_text(encoding="utf-8"))
    _replace(package, README, readme_text(description, [part.get("index") for part in data["parts"]]))
    _replace(package, FILE, json.dumps(description, indent=2) + "\n")
    return description


def read(package: str | Path) -> dict:
    """methods.json when it describes this very database.json; otherwise written again."""
    package = Path(package)
    try:
        stored = json.loads((package / FILE).read_text(encoding="utf-8"))
        if (stored.get("schema_version") == SCHEMA
                and stored.get("database_json_sha256") == sha256_file(package / "database.json")):
            return stored
    except (OSError, ValueError, AttributeError):
        pass
    try:
        return write(package)
    except OSError:  # a read-only database: the description is still given
        return describe(package)


def methods_of(description: dict | None, parts: int) -> list[str]:
    """Methods of a catalogue entry; entries of older workers carry no description."""
    if description and isinstance(description.get("methods"), list):
        return list(description["methods"])
    return [WHOLE] if parts == 1 else [PARTS]


def execution_for(method: str, search: str) -> str:
    """The job's execution mode for a method and a Kaiju search (mem/greedy)."""
    if method == WHOLE:
        return "monolithic"
    return "mem_replay" if search == "mem" else "greedy_replay"
