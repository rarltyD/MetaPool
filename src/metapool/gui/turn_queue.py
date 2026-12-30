"""The window's record of an analysis in turns: its samples, its settings, its turns.

One file per analysis in turns in work/turns/. Each step is written before the step that depends
on it begins (atomic_json; a write that fails stops the analysis — the record is how an
analysis stopped by Stop, a refusal or a closed window goes on, so it must not be skipped). When
Start is pressed again with the same samples and settings, the analysis continues where it
stopped: a turn whose job may have been created is asked for again with the same request key
(the worker answers the job it made, wsl_worker._created_for), a created turn is resumed, a
saved turn is not saved again, and no new turn begins before the one open is over: released
(and, when each turn is kept only in the chosen folder, its window copy deleted).
"""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import uuid

from metapool.core.files import with_lock_retry
from metapool.core.winpaths import io_path
from metapool.runtime.store import atomic_json, exclusive_file, file_lock_busy

FOLDER = ("work", "turns")
# a turn's steps, in order: its samples are chosen and its job is asked for (with a key), the job
# is created, completed (and the window's copy verified), its results saved to the chosen folder
# (or no folder was chosen), its copy in Linux deleted (wsl_worker.release_run), and — in an
# analysis that keeps each turn only in the chosen folder — the window's copy deleted once the
# saved one is verified (wsl_client.move_window_copy)
STEPS = ("creating", "created", "completed", "saved", "released", "moved")


def fingerprint(spec, output: str) -> str:
    """The settings and samples of an analysis in turns: equal only for the same analysis."""
    data = json.loads(json.dumps(asdict(spec), default=str))
    data["output"] = output
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def identity(path) -> list[int] | None:
    """A file as it is now: its size and time of change (None: no file)."""
    if path is None:
        return None
    stat = os.stat(io_path(path))
    return [stat.st_size, stat.st_mtime_ns]


class TurnQueue:
    def __init__(self, path: Path, data: dict):
        self.path, self.data = Path(path), data

    @staticmethod
    def folder(project_root) -> Path:
        return Path(project_root).joinpath(*FOLDER)

    @classmethod
    def unfinished(cls, project_root, spec, output: str) -> "TurnQueue | None":
        """The analysis in turns with these settings and samples that has not finished, if any.
        OSError when a record cannot be read now (it was passed over, and an analysis of
        days would have begun anew without a word); one that is not a record is passed over. Of two
        (two windows planned it at once, and only one ran it) the one that has turns."""
        records = cls._records(cls.folder(project_root), fingerprint(spec, output))
        return next((record for record in records if record.turns), records[0] if records else None)

    @classmethod
    def _records(cls, folder: Path, key: str) -> list["TurnQueue"]:
        """Every record of the analysis `key` that is not closed, the newest first."""
        found = []
        for path in sorted(folder.glob("*.json"), reverse=True) if folder.is_dir() else []:
            try:
                data = json.loads(with_lock_retry(lambda: path.read_text(encoding="utf-8")))
            except FileNotFoundError:
                continue
            except ValueError:
                continue
            if (isinstance(data, dict) and data.get("schema_version") == 1 and data.get("fingerprint") == key
                    and isinstance(data.get("turns"), list) and not data.get("finished")):
                found.append(cls(path, data))
        return found

    @classmethod
    def create(cls, project_root, spec, output: str, samples: list[dict], *, moves: bool = False) -> "TurnQueue":
        """`samples`: [{"r1", "r2", "label", "sha256"}] in the user's order — `sha256`: the files' bytes
        as they were counted for the plan ([R1, R2]; a turn's job must pin these, wsl_client.create);
        their size and time of change as they are now are kept too, for a quick check between turns.
        `moves`: each turn is kept only in the chosen folder — the plan the user confirmed
        said so; a record without it (made by build 8) keeps the window's copies."""
        if moves and not output:
            raise ValueError("Only a turn saved to a chosen folder can be kept there alone")
        started = datetime.now().astimezone()
        path = cls.folder(project_root) / f"{started:%Y%m%d-%H%M%S-%f}-{uuid.uuid4().hex[:8]}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [dict(sample, files=[identity(sample["r1"]), identity(sample.get("r2"))]) for sample in samples]
        queue = cls(path, {"schema_version": 1, "fingerprint": fingerprint(spec, output), "output": output,
                           "samples": rows, "started": started.isoformat(timespec="seconds"), "turns": [],
                           "finished": False, "moves": bool(moves)})
        queue.save()
        return queue

    @property
    def moves(self) -> bool:
        """Each turn is kept only in the chosen folder (the window's copy deleted)."""
        return bool(self.data.get("moves")) and bool(self.data.get("output"))

    @property
    def last_step(self) -> str:
        """The step that ends a turn: the window's copy deleted, else the Linux copy."""
        return "moved" if self.moves else "released"

    def save(self) -> None:
        atomic_json(self.path, self.data)

    @property
    def lock_path(self) -> Path:
        """One lock for an analysis, whichever record of it a window has."""
        return self.path.with_name(self.data["fingerprint"][:32] + ".lock")

    def held(self):
        """Held while a window runs this analysis («New window» opens a second one, and both
        would have taken the same samples and written over each other's record). JobError: another holds it."""
        return exclusive_file(self.lock_path, wait=1.0)

    def busy(self) -> bool:
        return file_lock_busy(self.lock_path)

    def reload(self) -> None:
        """The record as it is on the disk, while the analysis is held: another window may have gone further since
        this one read it. That window may also have a record of its own, when both planned the analysis at once or it
        was started anew there: then the one with turns goes on, or the samples in them would be analysed twice, and
        a record that has none is closed."""
        self.data = json.loads(with_lock_retry(lambda: self.path.read_text(encoding="utf-8")))
        others = [record for record in self._records(self.path.parent, self.data["fingerprint"])
                  if record.path != self.path]
        if self.abandoned or not self.turns:
            other = next((record for record in others if record.turns), others[0] if self.abandoned and others else None)
            if other is not None:
                if not self.abandoned:
                    self._close()
                self.path, self.data = other.path, other.data
        for record in others:
            if not record.turns and record.path != self.path:
                record._close()

    @property
    def abandoned(self) -> bool:
        """Closed to be started anew, here or in another window."""
        return bool(self.data.get("abandoned"))

    @property
    def samples(self) -> list[dict]:
        return self.data["samples"]

    @property
    def turns(self) -> list[dict]:
        return self.data["turns"]

    def done(self) -> list[int]:
        """Samples whose turn is over (its copy in Linux deleted; and the window's)."""
        return sorted(member for turn in self.turns if turn["step"] == self.last_step for member in turn["members"])

    def left(self) -> list[int]:
        """Samples in no turn yet, in the user's order."""
        taken = {member for turn in self.turns for member in turn["members"]}
        return [index for index in range(len(self.samples)) if index not in taken]

    def open_turn(self) -> dict | None:
        """The turn that was begun and is not over: it goes on before any other begins."""
        return next((turn for turn in self.turns if turn["step"] != self.last_step), None)

    def changed(self, members) -> list[int]:
        """Samples whose files are not as they were when the analysis in turns was planned:
        a turn of them is not begun; each job pins its own inputs from then on."""
        changed = []
        for member in members:
            sample = self.samples[member]
            try:
                now = [identity(sample["r1"]), identity(sample.get("r2"))]
            except OSError:
                now = None
            if now != sample["files"]:
                changed.append(member)
        return changed

    def begin(self, members: list[int]) -> dict:
        if not members or set(members) - set(self.left()):
            raise ValueError("A turn takes samples that are in no turn yet")
        turn = {"number": len(self.turns) + 1, "members": sorted(members), "step": "creating",
                "key": uuid.uuid4().hex}
        self.turns.append(turn)
        self.save()
        return turn

    def step(self, turn: dict, name: str, **values) -> None:
        if (name not in STEPS or STEPS.index(name) < STEPS.index(turn["step"])
                or STEPS.index(name) > STEPS.index(self.last_step)):
            raise ValueError("A turn's steps go forward only")
        turn.update(values, step=name)
        self.save()

    def finish(self) -> None:
        self.data["finished"] = True
        self.save()

    def abandon(self) -> None:
        """Started anew instead: this record is closed; its finished turns stay in Jobs. JobError: another
        window runs the analysis now."""
        with self.held():
            self.reload()
            self._close()

    def _close(self) -> None:
        self.data["finished"] = True
        self.data["abandoned"] = datetime.now().astimezone().isoformat(timespec="seconds")
        self.save()
