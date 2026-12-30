"""Time and memory of one job, from its command journal.

Every engine and coordinator command of a run is journalled in commands.jsonl
(runtime/jobs._LoggedRunner, store.append_command) with its elapsed time and the
peak memory the RAM limit saw. At the end of a job this module condenses that
journal into results/resources.json, which travels with the verified results to
Windows and into the saved folder's run log: what each stage took and how close
to the limit the job came, on the machine where it ran.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re

SCHEMA = 1
MAX_COMMANDS = 400  # the per-command list; stages always cover every command

_SUFFIXES = (".stdout.log", ".stderr.log", ".err.log", ".log")
_PART = re.compile(r"-(?:\d{6}|\d{12}|part\d+)$")
_CHUNK = re.compile(r"^(greedy)-\d{12}-(prepare)$")


def command_label(record: dict) -> str:
    """A short name of a journalled command from its log file name."""
    path = record.get("stdout")
    if not path or path == "session pipe":
        path = record.get("stderr") or ""
    name = Path(str(path)).name
    for suffix in _SUFFIXES:
        if name.endswith(suffix):
            return name[:-len(suffix)]
    return name or "command"


def stage_of(label: str) -> str:
    """The stage a command belongs to: its label without the number of its part or chunk. The preparations of
    the chunks (greedy-000000000257-prepare) are one stage; each was one of its own, and a line of the run log."""
    return _PART.sub("", _CHUNK.sub(r"\1-\2", label))


def _system() -> dict:
    facts = {"kernel": os.uname().release if hasattr(os, "uname") else None, "cpu_count": os.cpu_count()}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemTotal:"):
                facts["memory_total_mib"] = round(int(line.split()[1]) / 1024)
    except (OSError, ValueError):
        pass
    return facts


def _wall(intervals: list[tuple[float, float]]) -> float:
    """Seconds covered by the union of [start, end) intervals (parallel parts overlap)."""
    total, reach = 0.0, None
    for start, end in sorted(intervals):
        if reach is None or start > reach:
            total += end - start
            reach = end
        elif end > reach:
            total += end - reach
            reach = end
    return total


def _number(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _records(journal: Path):
    """The records of a journal, one at a time: a large analysis has a hundred thousand."""
    if not journal.is_file():
        return
    with journal.open(encoding="utf-8", errors="replace", newline="\n") as stream:
        for line in stream:
            try:
                record = json.loads(line)
            except ValueError:
                continue  # a torn last line of an interrupted run
            if isinstance(record, dict):
                yield record


def summarize(journal: Path, *, memory_budget_mb: int | None = None, parallel_parts: int | None = None,
              system: dict | None = None) -> dict:
    """resources.json of a run from its commands.jsonl (absent journal: no commands)."""
    stages: dict[str, dict] = {}
    commands, total = [], 0
    peak = None
    for record in _records(journal):
        label = command_label(record)
        seconds = float(record.get("elapsed_seconds") or 0.0)
        memory = _number(record.get("sampled_engine_peak_rss_mb"))
        # the job's peak: all engines together, else (an older journal) the largest single one
        for value in (memory, _number(record.get("sampled_job_peak_mb"))):
            if value is not None:
                peak = value if peak is None else max(peak, value)
        stage = stages.setdefault(stage_of(label), {"stage": stage_of(label), "commands": 0, "seconds": 0.0,
                                                    "wall_seconds": None, "peak_mib": None, "failed": 0,
                                                    "_intervals": [], "_untimed": 0.0})
        stage["commands"] += 1
        stage["seconds"] += seconds
        # "seconds" adds up the processes (parallel parts overlap); "wall_seconds" is
        # the time the stage really took (the union of its commands; a resume gap is not counted)
        start = _number(record.get("started_unix"))
        if start is not None:
            stage["_intervals"].append((start, start + seconds))
        else:
            stage["_untimed"] += seconds
        if memory is not None:
            stage["peak_mib"] = memory if stage["peak_mib"] is None else max(stage["peak_mib"], memory)
        if record.get("error"):
            stage["failed"] += 1
        total += 1
        if total <= MAX_COMMANDS:
            commands.append({"label": label, "seconds": round(seconds, 1),
                             "peak_mib": None if memory is None else round(memory),
                             "error": bool(record.get("error"))})
    for stage in stages.values():
        intervals, untimed = stage.pop("_intervals"), stage.pop("_untimed")
        if intervals:
            stage["wall_seconds"] = round(_wall(intervals) + untimed, 1)
        stage["seconds"] = round(stage["seconds"], 1)
        stage["peak_mib"] = None if stage["peak_mib"] is None else round(stage["peak_mib"])
    return {"schema_version": SCHEMA, "memory_budget_mib": memory_budget_mb, "parallel_parts": parallel_parts,
            "peak_mib": None if peak is None else round(peak),
            "peak_share_of_limit": (round(peak / memory_budget_mb, 3) if peak is not None and memory_budget_mb
                                    else None),
            "memory_measure": "private memory of the engines and coordinators (RssAnon + RssShmem), "
                              "sampled every 0.1 s; mapped files are not counted: the packed proteins and, "
                              "with the in-place builds, the part indexes",
            "system": system if system is not None else _system(),
            "stages": list(stages.values()),
            "commands": commands, "commands_total": total}

