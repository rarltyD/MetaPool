"""Runs an analysis in turns in the window's background thread: one ordinary job per turn.

Before each turn the samples still to run are planned again with the rooms measured then
(wsl_worker.plan_turns), and the first turn of that plan begins: its job is asked for with the
turn's request key, executed (the window's copy of its results published and verified, as for any
job), saved to the chosen folder when one was chosen, and released — its copy in Linux deleted
once the worker has read the window's copy again and found it equal to the job's certificate.
With a folder chosen, each turn is kept only there — saved whole (results/folder.py), read
again and found equal to the certificate, then the window's copy is deleted too, and the turn
opens from that folder. A failure, a refusal or Stop leaves the turn where it was
(gui/turn_queue.py); Start with the same samples and settings goes on from there. A sample that
does not fit is never left out silently: the analysis stops and names it.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path, PureWindowsPath
import shutil
import time

from metapool.core.winpaths import io_path
from metapool.gui import i18n
from metapool.gui.i18n import runtime, t
from metapool.gui.turn_queue import STEPS
from metapool.platform import native
from metapool.platform.disk import FLOOR, GIB, GUARD_SECONDS
from metapool.platform.process import ProcessCancelled
from metapool.platform.wsl_client import InputsChanged
from metapool.results.folder import SavedCopyError, folder_bytes


class TurnsError(ValueError):
    """The analysis in turns cannot go on until the user acts; it goes on from where it stopped."""


def room(value: float) -> str:
    """Bytes as GiB, the way the window's language writes a number."""
    return i18n.number(max(value, 0) / GIB, 1)


def windows_drive(path: str) -> str | None:
    """The disk the chosen results folder is on, as the worker names it (platform/disk.py)."""
    if native.HERE:
        from metapool.platform.disk import volume_of
        return volume_of(path) if path else None
    drive = PureWindowsPath(path).drive
    return drive.upper() if len(drive) == 2 and drive[1] == ":" else None


def plan_text(plan: dict, labels: list[str], *, mode: str) -> str:
    """The plan of an analysis in turns as the window shows it before it starts."""
    rows = plan["samples"]
    lines = [t("Analysis in turns: {count} samples, {reads} reads in all.", count=len(rows),
               reads=i18n.number(sum(row["objects"] for row in rows))), ""]
    for number, (turn, need) in enumerate(zip(plan["turns"], plan["needs"]), 1):
        lines.append(t("Turn {number}: {names} — {reads} reads, about {need} GiB of disk.", number=number,
                       names=", ".join(labels[i] for i in turn),
                       reads=i18n.number(sum(rows[i]["objects"] for i in turn)), need=room(need["planned"])))
    if plan["unfit"]:
        lines += ["", t("Do not fit the disk now even one at a time: {names}. They stay in the analysis: it stops "
                        "before them and says how much room they need.",
                        names=", ".join(labels[i] for i in plan["unfit"]))]
    if plan.get("moves"):
        lines += ["", t("Each turn is planned again when it begins, with the room then. When a turn is finished, "
                        "its results are saved to the chosen folder; its copy in Linux is deleted once the window's "
                        "copy is verified, and the window's copy once the saved one is read again and found equal "
                        "to the job's certificate, file by file. Jobs then opens the turn from that folder.")]
    else:
        lines += ["", t("Each turn is planned again when it begins, with the room then. When a turn is finished, the "
                        "window keeps its results (and saves them to the chosen folder), and its copy in Linux is "
                        "deleted once the window's copy is verified.")]
    if plan.get("stays", plan.get("copies")):
        lines.append(t("The results of every turn stay on the disk that holds MetaPool's data: about 2–4 KB a read. "
                       "A results folder on another disk keeps more room for the turns.") if native.HERE else
                     t("Drive {drive} holds MetaPool's Linux disk, and the results of every turn stay on it: about "
                       "2–4 KB a read. A results folder on another drive keeps more room for the turns.",
                       drive=plan.get("drive") or "?"))
    if mode == "mem_replay":
        lines.append(t("For MEM the plan counts the inputs and the results only; the disk guard watches the rest "
                       "while each turn runs."))
    lines += ["", t("Start the analysis in turns?")]
    return "\n".join(lines)


class TurnRunner:
    def __init__(self, controller, queue, spec, *, labels: list[str], output: str, save, remember, send, stop,
                 context):
        """`spec`: the job of all samples, sample i as the table shows it; `save`, `remember`: the
        window's own (_save_run_folder, _remember_run); `context(members)`: the run log's context
        of a turn; `send(kind, payload)`: events for the window."""
        self.controller, self.queue, self.spec, self.labels = controller, queue, spec, list(labels)
        self.output, self.save, self.remember, self.send, self.stop = output, save, remember, send, stop
        self.context = context

    def spec_of(self, members: list[int]):
        samples = [(self.spec.input1, self.spec.input2)] + list(self.spec.extra_samples)
        chosen = [samples[member] for member in members]
        return replace(self.spec, input1=chosen[0][0], input2=chosen[0][1], extra_samples=tuple(chosen[1:]),
                       sample_labels=tuple(self.labels[member] for member in members) if len(members) > 1 else ())

    def _check_stop(self) -> None:
        if self.stop.is_set():
            raise ProcessCancelled("Stopped")

    def run(self) -> dict:
        try:
            with self.queue.held():
                self.queue.reload()
                if self.queue.abandoned:
                    raise TurnsError(t("This analysis in turns was closed in another window, which starts it anew. "
                                       "Press “Start analysis” again."))
                return self._run()
        except ProcessCancelled as error:
            raise ProcessCancelled(t("Stopped. Press “Start analysis” again with the same samples and settings to continue the "
                                     "analysis in turns where it stopped.")) from error

    def _run(self) -> dict:
        last = None
        while True:
            self._check_stop()
            turn = self.queue.open_turn()
            if turn is None:
                left = self.queue.left()
                if not left:
                    self.queue.finish()
                    return {"turns": len(self.queue.turns), "samples": len(self.queue.samples), "last": last,
                            "output": self.output or None}
                changed = self.queue.changed(left)
                if changed:
                    raise TurnsError(self._changed_text(changed))
                self.send("turn_note", t("Planning the next turn: {count} samples left…", count=len(left)))
                plan = self.controller.plan_turns(self.spec_of(left), output_drive=windows_drive(self.output),
                                                  window_copy="deleted" if self.queue.moves else "kept")
                if not plan["turns"]:
                    raise TurnsError(self._unfit(plan, left))
                turn = self.queue.begin([left[i] for i in plan["turns"][0]])
            last = self._advance(turn)
            if turn["step"] != self.queue.last_step:
                # a turn not over would be begun again and again (it ends when moved)
                raise RuntimeError("Turn " + str(turn["number"]) + " did not end: " + turn["step"])

    def _changed_text(self, members: list[int]) -> str:
        return t("These samples changed after the analysis in turns was planned: {names}. "
                 "Start it anew with the files as they are now.",
                 names=", ".join(self.labels[i] for i in members))

    def _unfit(self, plan: dict, left: list[int]) -> str:
        rooms, worst = plan["rooms"], None
        for index, need in zip(plan["unfit"], plan["unfit_needs"]):
            kind = "planned" if need["planned"] > rooms["planned"] else "strict"
            short = need[kind] - rooms[kind]
            if worst is None or short > worst[0]:
                worst = (short, need[kind], rooms[kind])
        return t("These samples do not fit the disk even one at a time: {names}. The largest needs about {need} GiB "
                 "and {free} GiB can be written now. Free space, then press “Start analysis” again: the analysis in turns goes "
                 "on where it stopped.", names=", ".join(self.labels[left[i]] for i in plan["unfit"]),
                 need=room(worst[1]) if worst else "?", free=room(worst[2]) if worst else "?")

    def _advance(self, turn: dict) -> str:
        members = turn["members"]
        spec = self.spec_of(members)
        self.send("turn_note", t("Turn {number}: {names}", number=turn["number"],
                                 names=", ".join(self.labels[i] for i in members)))
        if "context" not in turn:
            context = self.context(members)
            self.queue.step(turn, turn["step"], context={key: value for key, value in context.items()
                                                         if key != "monotonic"})
        context = dict(turn["context"], monotonic=time.monotonic(), resumed=turn["step"] != "creating")
        if turn["step"] == "creating":
            # the key makes a create asked again answer the job it made (its answer lost) —
            # asked first, before the files are read again: that job pinned them as they were then
            run_id = self.controller.find_created(turn["key"])
            if run_id is None:
                # no job yet: the files must still be those the turns were planned with
                changed = self.queue.changed(members)
                expected = [self.queue.samples[member].get("sha256") for member in members]
                try:
                    if changed:
                        raise InputsChanged([members.index(member) for member in changed])
                    run_id = self.controller.create(spec, request_key=turn["key"], expected_inputs=expected,
                                                    output_drive=windows_drive(self.output))
                except InputsChanged as error:
                    raise TurnsError(self._changed_text([members[i] for i in error.samples])) from error
            self.queue.step(turn, "created", run_id=run_id)
            self.remember(run_id, spec, self.output, context)
        run_id = turn["run_id"]
        self.send("run_id", run_id)
        self._check_stop()
        # a completed job only loads and verifies the window's copy again
        path = self.controller.execute(run_id, cancel_event=self.stop)
        if turn["step"] == "created":
            self.queue.step(turn, "completed")
        if turn["step"] == "completed":
            saved = self._save(Path(path), run_id, spec, context, turn["number"]) if self.output else None
            self.queue.step(turn, "saved", saved_to=str(saved) if saved else None)
            if saved:
                self.send("saved", saved)
        if STEPS.index(turn["step"]) < STEPS.index("released"):
            self._check_stop()
            answer = self.controller.release_run(run_id)
            self.queue.step(turn, "released", freed_bytes=answer.get("freed_bytes"),
                            released_at=datetime.now().astimezone().isoformat(timespec="seconds"))
        if self.queue.moves:
            path = self._move(turn, Path(path), run_id, spec, context)
        self.send("turn_released", {"number": turn["number"], "run_id": run_id,
                                    "freed_bytes": (turn.get("freed_bytes") or 0) + (turn.get("moved_bytes") or 0),
                                    "folder": turn.get("saved_to") if self.queue.moves else None})
        return str(path)

    def _move(self, turn: dict, path: Path, run_id: str, spec, context: dict) -> Path:
        """The turn is kept only in the folder it was saved to — read again there and found
        equal to the job's certificate, every file — and the window's copy is deleted
        (wsl_client.move_results). A folder that is not a whole copy deletes nothing and stops the
        analysis; one that was removed since (after such a stop) is saved again first."""
        self._check_stop()
        folder = turn.get("saved_to")
        if not folder or not io_path(folder).is_dir():
            saved = self._save(path, run_id, spec, context, turn["number"])
            self.queue.step(turn, "released", saved_to=str(saved))
            self.send("saved", saved)
            folder = str(saved)
        self.send("turn_note", t("Turn {number}: reading the results saved in {folder} again before the window's "
                                 "copy is deleted…", number=turn["number"], folder=folder))
        try:
            answer = self.controller.move_results(run_id, Path(folder), check=self._check_stop)
        except SavedCopyError as error:
            raise TurnsError(t("The results of turn {number} saved in {folder} are not a whole copy of the job's "
                               "results ({reason}). Nothing was deleted: the window keeps its copy. Check that "
                               "folder, or remove it and the turn is saved again, then press “Start analysis” "
                               "again: the analysis in turns goes on where it stopped.", number=turn["number"],
                               folder=folder, reason=runtime(str(error)))) from error
        self.queue.step(turn, "moved", moved_bytes=answer.get("freed_bytes") or 0,
                        moved_at=datetime.now().astimezone().isoformat(timespec="seconds"))
        return Path(answer["classification"])

    @staticmethod
    def saved_folder(parent: Path, run_id: str) -> Path | None:
        """The folder this job's results were saved to before, if any: MetaPool_<run_id> (or a
        numbered one, as save_results_folder names it when the first is taken) whose run log is
        whole and names this job (a log cut short is not a save)."""
        for number in range(1, 100):
            folder = parent / (f"MetaPool_{run_id}" if number == 1 else f"MetaPool_{run_id}_{number}")
            try:
                log = json.loads((io_path(folder) / "run_log.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(log, dict) and log.get("run_id") == run_id:
                return folder
        return None

    def _save(self, path: Path, run_id: str, spec, context: dict, number: int) -> Path:
        parent = Path(self.output)
        existing = self.saved_folder(parent, run_id)
        if existing is not None:
            return existing     # saved before the analysis was stopped: not a second copy
        view = self.controller.result_view(path)
        # the chosen folder is another copy; on the drive of the Linux disk the floor stays
        # free. That drive is asked for now — a turn may go on in another session, the Linux disk on
        # another drive — and when it cannot be found, the floor is kept all the same.
        linux = self.controller.linux_drive()
        keep = FLOOR if linux is None or windows_drive(self.output) == linux else 0
        # a turn kept only in the folder is saved whole
        need = folder_bytes(Path(view["results_root"]), complete=self.queue.moves) + keep
        free = shutil.disk_usage(io_path(parent)).free
        if free < need:
            raise TurnsError(t("Saving the results of turn {number} needs {size} GiB in {folder}, which has {free} "
                               "GiB free. Free space there, then press “Start analysis” again: the analysis in turns goes on "
                               "where it stopped.", number=number, size=room(need), folder=str(parent),
                               free=room(free)))
        return self.save(path, run_id, spec, parent, context, check=self._save_check(parent, keep, number, need),
                         complete=self.queue.moves)

    def _save_check(self, parent: Path, keep: int, number: int, need: int):
        """Stop, and every half second while the files are copied: the floor of the Linux disk's
        drive (`keep`) — the drive is shared while a long copy runs. A save stopped
        here is removed whole; the turn is saved when the analysis goes on."""
        last = [time.monotonic()]

        def check():
            self._check_stop()
            now = time.monotonic()
            if not keep or now - last[0] < GUARD_SECONDS:
                return
            last[0] = now
            free = shutil.disk_usage(io_path(parent)).free
            if free < keep:
                raise TurnsError(t("Saving the results of turn {number} needs {size} GiB in {folder}, which has {free} "
                                   "GiB free. Free space there, then press “Start analysis” again: the analysis in turns goes on "
                                   "where it stopped.", number=number, size=room(need), folder=str(parent),
                                   free=room(free)))
        return check
