"""What was done to the reads of a sample before MetaPool got them.

`metapool trim` writes trimming.json beside the trimmed files as MetaCleaner writes cleaning.json. For a sample whose files are
the ones it names, byte for byte (SHA-256), this gives its entry; else nothing is claimed. Reads that went through both carry
the record of the first in that of the second. For the log of an analysis, and for shares of all reads before the cleaning.
"""

from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path

from metapool.cleaner.provenance import CLEANED, find_cleaning, sha256_of

RECORD = "trimming.json"
# MetaCleaner aligns whole reads (cleaner/clean.py, --end-to-end): what follows the end of a fragment does not match the host.
CLEANED_BEFORE = ("Samples that MetaCleaner has cleaned already: {count}. It knows a read of the host by its whole length, so those with an adapter or a "
                  "poor tail at their end have stayed. It is better to trim the files of the sequencer first and to clean the trimmed ones.")


def find_trimming(first: str | Path, second: str | Path | None = None, digest: Callable[[Path], str] = sha256_of) -> dict | None:
    """How the files of one sample (R1, R2 or None) were trimmed; None when they were not, or the record does not say it whole: a
    damaged one never stops an analysis. `digest`: the SHA-256 of a file, for who has just read it."""
    files = [Path(path) for path in (first, second) if path is not None]
    try:
        report = files[0].with_name(RECORD)
        record = json.loads(report.read_text(encoding="utf-8"))
        if record["kind"] != "trimming":
            return None
        for sample in record["samples"]:
            pins = {one["file"]: one for one in sample["outputs"]}
            if list(pins) != [path.name for path in files]:
                continue
            if any(path.stat().st_size != pins[path.name]["size_bytes"] or digest(path) != pins[path.name]["sha256"] for path in files):
                return None
            records, kept = int(sample["records"]), int(sample["kept"])
            return {"label": sample["label"], "paired": len(files) == 2, "records_before": records, "kept": kept,
                    "adapters": str(sample["adapters"]), "settings": dict(record["settings"]), "fastp_version": record["fastp"]["version"],
                    "metapool_version": record["version"], "cleaning": sample.get("cleaning"), "trimming_json": str(report),
                    "trimming_json_sha256": sha256_of(report)} if 0 <= kept <= records else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def seem_cleaned(files) -> int:
    """How many of these (first) files MetaCleaner has written, by their names and its record beside them: enough for an advice, not for numbers."""
    return sum(CLEANED.search(Path(file).name) is not None and Path(file).with_name("cleaning.json").is_file() for file in files)


def samples_history(samples: list[dict]) -> dict:
    """For the run context's samples ({"r1", "r2", …}): {"cleaning": their facts from MetaCleaner, "trimming": those from here}, in
    the order of the samples with None for one it was not done to; None in place of a list with no facts."""
    cleanings, trimmings = [], []
    for sample in samples:
        files = sample["r1"], sample.get("r2")
        cleaning, trimming = find_cleaning(*files), find_trimming(*files)
        if trimming and isinstance(trimming["cleaning"], dict):         # cleaned, then trimmed
            cleaning = dict(trimming["cleaning"], kept_after_trimming=trimming["kept"])
        elif cleaning and isinstance(cleaning["trimming"], dict):       # trimmed, then cleaned
            trimming = cleaning["trimming"]
        cleanings.append(cleaning)
        trimmings.append(trimming)
    return {"cleaning": cleanings if any(cleanings) else None, "trimming": trimmings if any(trimmings) else None}
