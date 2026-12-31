"""Was a MetaPool sample cleaned by MetaCleaner?

MetaCleaner writes cleaning.json beside the cleaned files. For a sample whose
files sit in such a folder, this finds its entry and checks that the files are the
ones MetaCleaner wrote: the same names, sizes and SHA-256. Only then MetaPool counts
shares against the reads before cleaning; otherwise the sample is treated as
ordinary reads (nothing is claimed). Used by the MetaPool window (run log, result
shares) and is plain Python, so it runs on Windows and in Linux alike.
"""

from __future__ import annotations

from collections.abc import Callable
import hashlib
import json
from pathlib import Path
import re

# The file of a sample's cleaned reads, as MetaCleaner names it. What stands before belongs to the sample's own name:
# reads that were cleaned once already («water.clean») leave «water.clean.host.fq.gz» when they are cleaned again.
CLEANED = re.compile(r"\.clean\.f[aq]\.gz\Z")


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def find_cleaning(first: str | Path, second: str | Path | None = None, digest: Callable[[Path], str] = sha256_of) -> dict | None:
    """The MetaCleaner facts of one sample (R1, R2 or None), or None when there are none or they do not match.
    `digest`: the SHA-256 of a file, for who has just read it.

    A cleaning.json that is damaged, hand-edited or of another layout also gives None (the
    sample then counts as ordinary reads): it must never stop an analysis from starting."""
    try:
        return _find_cleaning(Path(first), None if second is None else Path(second), digest)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _find_cleaning(first: Path, second: Path | None, digest: Callable[[Path], str]) -> dict | None:
    report = first.parent / "cleaning.json"
    data = json.loads(report.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("program") != "MetaCleaner":
        return None
    samples = data.get("samples", [])
    if not isinstance(samples, list):
        return None
    files = [first] + ([second] if second else [])
    for sample in samples:
        if not isinstance(sample, dict):
            continue
        outputs = {item.get("file"): item for item in sample.get("outputs", []) if isinstance(item, dict)}
        # With --keep-host the reads taken away are in `outputs` as well: they are no cleaned reads, and this
        # record's counts would be given for them. The files must be the cleaned reads of this sample, each once.
        cleaned = sorted(name for name in outputs if CLEANED.search(str(name)))
        if sorted(path.name for path in files) != cleaned or bool(sample.get("paired")) != (second is not None):
            continue
        for path in files:
            pin = outputs[path.name]
            if "size_bytes" in pin and path.stat().st_size != pin["size_bytes"]:
                return None
            if digest(path) != pin.get("sha256"):
                return None
        records, removed, kept = int(sample["records"]), int(sample["removed"]), int(sample["kept"])
        if min(records, removed, kept) < 0 or removed + kept != records:
            return None  # counts that do not balance are not MetaCleaner's
        cleaning_sha = sha256_of(report)
        host = data.get("host") or {}
        if not isinstance(host, dict):
            host = {}
        return {"label": sample.get("label"), "records_before": records,
                "removed": removed, "kept": kept, "paired": bool(sample.get("paired")),
                "too_short_to_judge": int(sample.get("too_short_to_judge", 0)), "trimming": sample.get("trimming"),
                "host": {key: host.get(key) for key in ("id", "organism", "accession", "kept")},
                "metacleaner_version": data.get("version"), "cleaning_json": str(report),
                "cleaning_json_sha256": cleaning_sha}
    return None


def before_cleaning(cleaning: list[dict | None] | None, number: int | None) -> int | None:
    """Reads (pairs) before cleaning of sample `number` (1-based), or of all samples when None.
    None when any sample involved was not cleaned: a mixed total would mean nothing."""
    if not cleaning:
        return None
    chosen = cleaning if number is None else cleaning[number - 1:number]
    if not chosen or any(entry is None for entry in chosen):
        return None
    return sum(entry["records_before"] for entry in chosen)


def trimmed_after(cleaning: list[dict | None] | None) -> bool:
    """Whether some of these cleaned reads were trimmed then (trim/provenance.py): fewer of them came to MetaPool than were left by the cleaning."""
    return any(entry is not None and "kept_after_trimming" in entry for entry in cleaning or [])


def cleaning_folders(root: str | Path) -> list[dict]:
    """The per-sample folders of MetaCleaner's results folder, newest first: each with
    its cleaning.json for exactly one sample and its cleaned files present. For MetaPool's
    «From MetaCleaner»; the files are checked by SHA-256 later, when the analysis starts."""
    found = []
    try:
        folders = [path for path in Path(root).iterdir() if path.is_dir() and not path.name.startswith(".")]
    except OSError:
        return []
    for folder in folders:
        try:
            data = json.loads((folder / "cleaning.json").read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("program") != "MetaCleaner" or len(data.get("samples", [])) != 1:
                continue
            sample = data["samples"][0]
            cleaned = [folder / item["file"] for item in sample.get("outputs", [])
                       if isinstance(item, dict) and CLEANED.search(str(item.get("file", "")))]
            paired = bool(sample.get("paired"))
            if len(cleaned) != (2 if paired else 1) or not all(path.is_file() for path in cleaned):
                continue
            host = data.get("host") or {}
            found.append({"folder": str(folder), "label": str(sample.get("label") or folder.name), "paired": paired,
                          "files": [str(path) for path in cleaned], "records": int(sample["records"]),
                          "removed": int(sample["removed"]), "kept": int(sample["kept"]),
                          "host": str(host.get("organism") or host.get("id") or ""),
                          "finished": str(data.get("finished_utc") or "")})
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return sorted(found, key=lambda item: item["finished"], reverse=True)
