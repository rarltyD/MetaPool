"""The window runs an analysis in turns — one ordinary job per turn, each planned when it
begins, created once (a lost answer included), saved, then released; Stop, a refusal or a failure
leaves the turn where it was and Start goes on from there (one job per turn, no sample
skipped, no turn before the open one is released)."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch

from metapool.core.models import KaijuProfile
from metapool.gui import i18n
from metapool.gui.turn_queue import STEPS, TurnQueue
from metapool.gui.turn_runner import TurnRunner, TurnsError, plan_text, windows_drive
from metapool.platform.process import ProcessCancelled
from metapool.platform.wsl_client import InputsChanged
from metapool.runtime.jobs import JobError, JobSpec
from metapool.runtime.turns import count_sample

CAPACITY = 10      # the fake disk: a turn takes samples while their reads add up to no more than this


class Controller:
    """What the runner asks of WslJobController, with a disk of CAPACITY reads."""

    def __init__(self, root: Path, sizes: list[int], files: list[str]):
        self.root, self.sizes, self.files = root, dict(zip(files, sizes)), files
        self.calls, self.jobs, self.released = [], {}, set()
        self.fail = {}        # operation -> exception raised once
        self.drive = "G:"     # the drive of the Linux disk, as the worker finds it now

    def _maybe_fail(self, operation):
        error = self.fail.pop(operation, None)
        if error is not None:
            raise error

    def plan_turns(self, spec, output_drive=None, window_copy="kept"):
        self.calls.append(("plan", window_copy))
        open_jobs = [run for run in self.jobs if run not in self.released]
        assert not open_jobs, "a turn is planned only once every earlier turn is released"
        samples = [str(spec.input1)] + [str(first) for first, _ in spec.extra_samples]
        rows = [{"objects": self.sizes[name]} for name in samples]
        order = sorted(range(len(rows)), key=lambda i: (-rows[i]["objects"], i))
        turns, left = [], list(order)
        while left:
            turn, total = [], 0
            for index in list(left):
                if total + rows[index]["objects"] <= CAPACITY:
                    turn.append(index)
                    total += rows[index]["objects"]
                    left.remove(index)
            if not turn:
                break
            turns.append(sorted(turn))
        need = lambda members: {"planned": sum(rows[i]["objects"] for i in members) * 2 ** 30, "strict": 0}
        return {"samples": rows, "turns": turns, "unfit": sorted(left), "needs": [need(t) for t in turns],
                "unfit_needs": [need([i]) for i in sorted(left)], "rooms": {"planned": CAPACITY * 2 ** 30, "strict": 2 ** 40},
                "drive": "G:", "levels": True, "copies": 1}

    def find_created(self, request_key):
        self.calls.append(("find", request_key))
        return next((run_id for run_id, job in self.jobs.items() if job["key"] == request_key), None)

    def linux_drive(self):
        self.calls.append(("drive", None))
        return self.drive

    def create(self, spec, *, request_key=None, expected_inputs=None, output_drive=None):
        members = [str(spec.input1)] + [str(first) for first, _ in spec.extra_samples]
        self.calls.append(("create", tuple(members)))
        existing = self.find_created(request_key)
        if existing is not None:
            return existing                         # the worker answers the job it made
        # as wsl_client.create: the files are pinned as they are now, and must be what was counted
        now = [[hashlib.sha256(Path(name).read_bytes()).hexdigest()] for name in members]
        if expected_inputs is not None:
            changed = [i for i, (a, b) in enumerate(zip(now, expected_inputs)) if b is not None and list(b) != a]
            if changed:
                raise InputsChanged(changed)
        run_id = f"run{len(self.jobs) + 1}"
        self.jobs[run_id] = {"key": request_key, "members": members, "labels": spec.sample_labels,
                             "output_drive": output_drive}
        self._maybe_fail("create")                  # made, but the answer is lost
        return run_id

    def execute(self, run_id, cancel_event=None):
        self.calls.append(("execute", run_id))
        self._maybe_fail("execute")
        results = self.root / "cache" / run_id / "results"
        results.mkdir(parents=True, exist_ok=True)
        (results / "classification.tsv").write_text("C\tmp1\t1\n", encoding="utf-8")
        return results / "classification.tsv"

    def result_view(self, path):
        return {"results_root": str(Path(path).parent)}

    def release_run(self, run_id):
        self.calls.append(("release", run_id))
        self._maybe_fail("release")
        self.released.add(run_id)
        return {"run_id": run_id, "released": True, "freed_bytes": 2 ** 30}

    def move_results(self, run_id, folder, *, check=None):
        # the window's copy goes only after the Linux copy, and only to a folder that exists
        self.calls.append(("move", run_id))
        assert run_id in self.released and Path(folder).is_dir()
        if check is not None:
            check()
        self._maybe_fail("move")
        return {"folder": str(folder), "freed_bytes": 2 ** 29, "classification": str(Path(folder) / "raw/classification.tsv")}


_LANGUAGE = []


def setUpModule():
    # the messages are checked in English; other tests may leave another window language set
    from metapool.gui import i18n
    _LANGUAGE.append(i18n.language())
    i18n.set_language("en")


def tearDownModule():
    from metapool.gui import i18n
    i18n.set_language(_LANGUAGE.pop())


class TurnRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.sizes = [3, 7, 2, 6, 4]                       # reads per sample (the fake disk holds 10)
        self.files = []
        for number, size in enumerate(self.sizes, 1):
            path = self.root / f"s{number}_R1.fa"
            path.write_bytes(b">r\nACGT\n" * size)
            self.files.append(str(path))
        self.labels = [f"s{number}" for number in range(1, len(self.sizes) + 1)]
        self.spec = JobSpec(engine_build_id="build", database_root="db", input1=self.files[0], input2=None,
                            profile=KaijuProfile(mode="greedy"), memory_budget_mb=4096, mode="greedy_replay",
                            extra_samples=tuple((path, None) for path in self.files[1:]),
                            sample_labels=tuple(self.labels))
        self.output = str(self.root / "out")
        Path(self.output).mkdir()
        self.controller = Controller(self.root, self.sizes, self.files)
        self.saved, self.remembered, self.events, self.completes = [], [], [], []
        self.queue = TurnQueue.create(self.root, self.spec, self.output, self.samples())

    def samples(self):
        """As the window records them: with the SHA-256 the plan's count gave each file."""
        return [{"r1": path, "r2": None, "label": label,
                 "sha256": count_sample(path)["sha256"]}
                for path, label in zip(self.files, self.labels)]

    def tearDown(self):
        self.temporary.cleanup()

    def save(self, path, run_id, spec, parent, context, check=None, complete=False):
        if check is not None:
            check()
        self.completes.append(complete)
        for number in range(1, 100):               # as save_results_folder names the folder
            folder = Path(parent) / (f"MetaPool_{run_id}" if number == 1 else f"MetaPool_{run_id}_{number}")
            if not folder.exists():
                break
        folder.mkdir()
        (folder / "run_log.json").write_text(json.dumps({"run_id": run_id}), encoding="utf-8")
        self.saved.append((run_id, [sample["label"] for sample in context["samples"]]))
        return folder

    def runner(self, queue=None, stop=None):
        return TurnRunner(self.controller, queue or self.queue, self.spec, labels=self.labels, output=self.output,
                          save=self.save, remember=lambda *a: self.remembered.append(a[0]),
                          send=lambda kind, payload: self.events.append((kind, payload)),
                          stop=stop or threading.Event(),
                          context=lambda members: {"started": "now", "monotonic": 0.0,
                                                   "samples": [{"label": self.labels[m]} for m in members]})

    def reopened(self):
        """The record as the window finds it again after a restart."""
        return TurnQueue.unfinished(self.root, self.spec, self.output)

    def test_every_sample_once_largest_first_each_turn_released_before_the_next(self):
        summary = self.runner().run()
        self.assertEqual(summary["samples"], 5)
        jobs = self.controller.jobs
        # turn 1: the largest (7) and what fits beside it (3); then 6 and 4; then 2
        self.assertEqual([job["members"] for job in jobs.values()],
                         [[self.files[0], self.files[1]], [self.files[3], self.files[4]], [self.files[2]]])
        self.assertEqual(jobs["run1"]["labels"], ("s1", "s2"))      # the batch keeps the user's names
        self.assertEqual(jobs["run3"]["labels"], ())                # one sample: an ordinary job
        self.assertEqual(self.controller.released, {"run1", "run2", "run3"})
        self.assertEqual([run for run, _ in self.saved], ["run1", "run2", "run3"])
        self.assertEqual(self.remembered, ["run1", "run2", "run3"])
        self.assertIsNone(self.reopened())                          # finished
        self.assertEqual(summary["last"], str(self.root / "cache/run3/results/classification.tsv"))
        operations = [operation for operation, _ in self.controller.calls]
        # the created job is asked for first; the drive of the Linux disk is asked before each save
        self.assertEqual(operations, ["plan", "find", "create", "find", "execute", "drive", "release"] * 3)
        self.assertEqual({job["output_drive"] for job in jobs.values()}, {windows_drive(self.output)})
        # a record of an older version: the window keeps its copies, saved in the layout
        self.assertEqual([value for operation, value in self.controller.calls if operation == "plan"], ["kept"] * 3)
        self.assertEqual(self.completes, [False] * 3)

    def moving(self, root="moves"):
        """An analysis that keeps each turn only in the chosen folder."""
        return TurnQueue.create(self.root / root, self.spec, self.output, self.samples(), moves=True)

    def test_with_a_folder_each_turn_is_kept_only_there(self):
        queue = self.moving()
        summary = self.runner(queue).run()
        operations = [operation for operation, _ in self.controller.calls]
        # the window's copy goes after the Linux copy, before the next turn is planned
        self.assertEqual(operations, ["plan", "find", "create", "find", "execute", "drive", "release", "move"] * 3)
        self.assertEqual([value for operation, value in self.controller.calls if operation == "plan"], ["deleted"] * 3)
        self.assertEqual(self.completes, [True] * 3)                        # each turn saved whole
        self.assertEqual([turn["step"] for turn in queue.turns], ["moved"] * 3)
        self.assertEqual(summary["last"], str(Path(self.output) / "MetaPool_run3" / "raw" / "classification.tsv"))
        released = [payload for kind, payload in self.events if kind == "turn_released"]
        self.assertEqual([event["folder"] for event in released],
                         [str(Path(self.output) / f"MetaPool_run{number}") for number in (1, 2, 3)])
        self.assertEqual({event["freed_bytes"] for event in released}, {2 ** 30 + 2 ** 29})
        self.assertIsNone(TurnQueue.unfinished(self.root / "moves", self.spec, self.output))

    def test_a_saved_copy_that_is_not_whole_deletes_nothing_and_is_read_again_on_start(self):
        from metapool.results.folder import SavedCopyError
        self.controller.fail["move"] = SavedCopyError("The saved copy lacks the file raw/greedy_coverage.jsonl")
        with self.assertRaises(TurnsError) as refused:
            self.runner(self.moving()).run()
        self.assertIn("The results of turn 1 saved in", str(refused.exception))
        self.assertIn("are not a whole copy of the job's results (The saved copy lacks the file "
                      "raw/greedy_coverage.jsonl). Nothing was deleted: the window keeps its copy.", str(refused.exception))
        queue = TurnQueue.unfinished(self.root / "moves", self.spec, self.output)
        self.assertEqual(queue.open_turn()["step"], "released")              # its Linux copy is gone, not its window's
        self.assertEqual(queue.left(), [2, 3, 4])                            # no other turn begins before it is over
        self.runner(queue).run()
        self.assertEqual([run for run, _ in self.saved], ["run1", "run2", "run3"])   # the same folder, read again
        self.assertEqual([run for operation, run in self.controller.calls if operation == "move"],
                         ["run1", "run1", "run2", "run3"])

    def test_a_saved_folder_removed_before_the_move_is_saved_again(self):
        from metapool.results.folder import SavedCopyError
        self.controller.fail["move"] = SavedCopyError("The saved copy differs from the job's certificate in the file "
                                                      "raw/classification.tsv")
        with self.assertRaises(TurnsError):
            self.runner(self.moving()).run()
        queue = TurnQueue.unfinished(self.root / "moves", self.spec, self.output)
        shutil.rmtree(queue.open_turn()["saved_to"])            # removed, as the message says
        self.runner(queue).run()
        self.assertEqual([run for run, _ in self.saved], ["run1", "run1", "run2", "run3"])
        self.assertEqual(self.completes, [True] * 4)
        self.assertEqual([turn["step"] for turn in queue.turns], ["moved"] * 3)

    def test_a_turn_that_does_not_end_is_never_begun_again(self):
        # a guard: the runner never goes round the same turn for ever
        with patch.object(TurnRunner, "_move", lambda runner, turn, path, *rest: path):
            with self.assertRaisesRegex(RuntimeError, "Turn 1 did not end: released"):
                self.runner(self.moving()).run()
        self.assertEqual([operation for operation, _ in self.controller.calls].count("execute"), 1)

    def test_stop_before_the_windows_copy_goes_deletes_nothing(self):
        stop = threading.Event()
        runner = self.runner(self.moving(), stop)
        real = self.controller.release_run

        def released_then_stopped(run_id):
            answer = real(run_id)
            stop.set()                                         # Stop pressed while the Linux copy went
            return answer

        self.controller.release_run = released_then_stopped
        with self.assertRaises(ProcessCancelled):
            runner.run()
        self.assertNotIn("move", [operation for operation, _ in self.controller.calls])
        queue = TurnQueue.unfinished(self.root / "moves", self.spec, self.output)
        self.assertEqual(queue.open_turn()["step"], "released")
        self.controller.release_run = real
        self.runner(queue).run()
        self.assertEqual([turn["step"] for turn in queue.turns], ["moved"] * 3)

    def test_a_lost_create_answer_is_asked_again_and_makes_no_second_job(self):
        self.controller.fail["create"] = ConnectionError("the window lost the worker")
        with self.assertRaises(ConnectionError):
            self.runner().run()
        queue = self.reopened()
        self.assertEqual(queue.open_turn()["step"], "creating")
        self.runner(queue).run()
        self.assertEqual(len(self.controller.jobs), 3)              # one job per turn

    def test_stop_leaves_the_turn_and_start_goes_on_without_creating_it_again(self):
        self.controller.fail["execute"] = ProcessCancelled("Stop")
        with self.assertRaises(ProcessCancelled) as stopped:
            self.runner().run()
        self.assertIn("Press “Start analysis” again", str(stopped.exception))
        queue = self.reopened()
        self.assertEqual((queue.open_turn()["step"], queue.open_turn()["run_id"]), ("created", "run1"))
        self.runner(queue).run()
        creates = [members for operation, members in self.controller.calls if operation == "create"]
        self.assertEqual(len(creates), 3)
        # a Stop pressed before the next step: nothing more begins
        stop = threading.Event()
        stop.set()
        other = TurnQueue.create(self.root / "again", self.spec, self.output, self.samples())
        with self.assertRaises(ProcessCancelled):
            self.runner(other, stop).run()
        self.assertEqual(other.turns, [])

    def test_a_failed_save_keeps_the_linux_copy_and_is_saved_once_on_start(self):
        calls = []

        def failing(*arguments, **keywords):
            calls.append(1)
            raise OSError("the folder's drive went away")

        runner = self.runner()
        runner.save = failing
        with self.assertRaisesRegex(OSError, "went away"):
            runner.run()
        self.assertEqual(self.controller.released, set())            # nothing released without the save
        queue = self.reopened()
        self.assertEqual(queue.open_turn()["step"], "completed")
        self.runner(queue).run()
        self.assertEqual(self.controller.released, {"run1", "run2", "run3"})
        # saved, then stopped before the record said so: the saved folder is found, not copied again
        self.saved.clear()
        self.controller.jobs.clear()
        self.controller.released.clear()
        for folder in list(Path(self.output).iterdir()):
            folder.rename(folder.with_name(folder.name + "-old"))
        second = self.root / "second"
        queue = TurnQueue.create(second, self.spec, self.output, self.samples())
        self.controller.fail["release"] = ConnectionError("lost")
        with self.assertRaises(ConnectionError):
            self.runner(queue).run()
        turn = queue.open_turn()
        self.assertEqual((turn["step"], self.saved), ("saved", [("run1", ["s1", "s2"])]))
        turn["step"] = "completed"                  # as if the record had not been written
        queue.save()
        self.runner(TurnQueue.unfinished(second, self.spec, self.output)).run()
        self.assertEqual([run for run, _ in self.saved], ["run1", "run2", "run3"])   # each saved once
        self.assertEqual(self.controller.released, {"run1", "run2", "run3"})

    def test_a_save_the_folder_cannot_hold_is_refused_before_it_starts(self):
        from metapool.gui import turn_runner
        usage = type("Usage", (), {"free": 10})()
        with patch.object(turn_runner.shutil, "disk_usage", return_value=usage):
            with self.assertRaises(TurnsError) as refused:
                self.runner().run()
        self.assertIn("Saving the results of turn 1 needs", str(refused.exception))
        self.assertEqual(self.saved, [])
        self.assertEqual(self.controller.released, set())

    def test_a_sample_that_never_fits_stops_the_analysis_and_is_named(self):
        self.controller.sizes[self.files[2]] = 12                    # s3 alone needs more than the disk
        with self.assertRaises(TurnsError) as refused:
            self.runner().run()
        self.assertIn("do not fit the disk even one at a time: s3", str(refused.exception))
        self.assertEqual(self.controller.released, {"run1", "run2"})  # the others ran first
        queue = self.reopened()
        self.assertEqual(queue.left(), [2])                           # still in the analysis, not dropped

    def test_a_sample_changed_since_the_plan_is_not_run(self):
        Path(self.files[2]).write_bytes(b"changed!")
        with self.assertRaises(TurnsError) as refused:
            self.runner().run()
        self.assertIn("changed after the analysis in turns was planned: s3", str(refused.exception))
        self.assertEqual(self.controller.jobs, {})

    def test_a_turn_begun_but_not_created_checks_its_files_first(self):
        # stopped after the turn was recorded and before its job was made; then a file of it
        # is replaced by one of the same size and time of change — size and time cannot tell
        turn = self.queue.begin([0, 1])
        path = Path(self.files[1])
        status = path.stat()
        path.write_bytes(b"y" * status.st_size)
        os.utime(path, ns=(status.st_atime_ns, status.st_mtime_ns))
        self.assertEqual(self.queue.changed([0, 1]), [])
        with self.assertRaises(TurnsError) as refused:
            self.runner().run()
        self.assertIn("changed after the analysis in turns was planned: s2", str(refused.exception))
        self.assertEqual(self.controller.jobs, {})
        self.assertEqual(self.reopened().open_turn()["step"], "creating")
        # and a file whose size changed is refused before any is read
        path.write_bytes(b"z" * (status.st_size + 1))
        with self.assertRaises(TurnsError):
            self.runner(self.reopened()).run()
        self.assertEqual([op for op, _ in self.controller.calls].count("create"), 1)
        self.assertEqual(turn["key"], self.reopened().open_turn()["key"])

    def test_a_lost_answer_is_found_before_the_files_are_read_again(self):
        # the job was made, its answer lost, and an original changed since: the job made
        # then is the turn's (it pinned the files as they were), nothing is read or refused
        self.controller.fail["create"] = ConnectionError("lost")
        with self.assertRaises(ConnectionError):
            self.runner().run()
        Path(self.files[0]).write_bytes(b"changed")            # s1, in the first turn with s2
        self.runner(self.reopened()).run()
        self.assertEqual(len(self.controller.jobs), 3)
        self.assertEqual(self.controller.released, {"run1", "run2", "run3"})

    def test_a_turn_saved_in_a_later_session_asks_for_the_drive_of_the_linux_disk(self):
        # a completed turn saved after the window was closed and opened again kept no floor
        from metapool.gui import turn_runner
        from metapool.platform.disk import FLOOR

        def failing(*arguments, **keywords):
            raise OSError("the folder's drive went away")

        runner = self.runner()
        runner.save = failing
        with self.assertRaises(OSError):
            runner.run()
        need = turn_runner.folder_bytes(self.root / "cache" / "run1" / "results")
        usage = type("Usage", (), {"free": need + FLOOR - 1})()
        for drive in (windows_drive(self.output), None):       # the same drive, or not found: the floor
            self.controller.drive = drive
            with patch.object(turn_runner.shutil, "disk_usage", return_value=usage):
                with self.assertRaises(TurnsError) as refused:
                    self.runner(self.reopened()).run()
            self.assertIn("Saving the results of turn 1 needs", str(refused.exception))
        self.controller.drive = "Q:"                            # another drive: the folder's own room
        with patch.object(turn_runner.shutil, "disk_usage", return_value=usage):
            self.runner(self.reopened()).run()
        self.assertEqual(self.controller.released, {"run1", "run2", "run3"})

    def test_a_save_stops_when_the_drive_of_the_linux_disk_falls_to_the_floor(self):
        from metapool.gui import turn_runner
        from metapool.platform.disk import FLOOR
        runner = self.runner()
        check = runner._save_check(Path(self.output), FLOOR, 1, 2 * FLOOR)
        clock = iter([100.0, 100.1, 101.0])
        low = type("Usage", (), {"free": FLOOR - 1})()
        with patch.object(turn_runner.time, "monotonic", side_effect=lambda: next(clock)), \
                patch.object(turn_runner.shutil, "disk_usage", return_value=low):
            check = runner._save_check(Path(self.output), FLOOR, 1, 2 * FLOOR)   # made at 100.0
            check()                                             # 100.1: not yet half a second
            with self.assertRaises(TurnsError):
                check()                                         # 101.0: the drive is looked at
        stop = threading.Event()
        stop.set()
        with self.assertRaises(ProcessCancelled):
            self.runner(stop=stop)._save_check(Path(self.output), 0, 1, 1)()   # Stop works in a save

    def test_a_save_is_found_only_by_a_whole_run_log_of_its_job(self):
        parent = Path(self.output)
        self.assertIsNone(TurnRunner.saved_folder(parent, "run1"))
        (parent / "MetaPool_run1").mkdir()
        (parent / "MetaPool_run1" / "run_log.json").write_text('{"run_id": "ru', encoding="utf-8")   # cut short
        self.assertIsNone(TurnRunner.saved_folder(parent, "run1"))
        (parent / "MetaPool_run1_2").mkdir()
        (parent / "MetaPool_run1_2" / "run_log.json").write_text('{"run_id": "run9"}', encoding="utf-8")
        self.assertIsNone(TurnRunner.saved_folder(parent, "run1"))
        (parent / "MetaPool_run1_3").mkdir()
        (parent / "MetaPool_run1_3" / "run_log.json").write_text('{"run_id": "run1"}', encoding="utf-8")
        self.assertEqual(TurnRunner.saved_folder(parent, "run1"), parent / "MetaPool_run1_3")

    def test_a_record_that_cannot_be_written_stops_before_the_job_is_asked_for(self):
        with patch("metapool.gui.turn_queue.atomic_json", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.runner().run()
        self.assertEqual(self.controller.jobs, {})

    def test_two_windows_never_run_one_analysis(self):
        # «New window» opens a second one; both would have taken the same samples
        other = self.reopened()
        with other.held():
            self.assertTrue(self.queue.busy())
            with self.assertRaisesRegex(JobError, "already owned"):
                self.runner().run()
        self.assertEqual((self.controller.jobs, self.controller.calls), ({}, []))
        self.assertFalse(self.queue.busy())
        self.runner().run()
        # this window read the record before the other one finished it: read again, nothing runs twice
        calls = len(self.controller.calls)
        self.assertEqual(other.turns, [])
        self.assertEqual(self.runner(queue=other).run()["samples"], len(self.sizes))
        self.assertEqual(len(self.controller.calls), calls)
        self.assertFalse(other.busy())


    def test_two_windows_that_planned_it_at_once_go_on_with_one_record(self):
        # both wrote a record before either ran; the first one stopped after a turn, and the second one
        # then analysed the same samples again from its own record
        second = TurnQueue.create(self.root, self.spec, self.output, self.samples())
        self.assertNotEqual(second.path, self.queue.path)
        stop = threading.Event()
        runner = self.runner(stop=stop)
        runner.send = lambda kind, payload: stop.set() if kind == "turn_released" else None
        with self.assertRaises(ProcessCancelled):
            runner.run()
        begun = [turn["members"] for turn in self.queue.turns]
        self.assertTrue(begun and self.queue.left())
        first, record = self.queue.path, second.path
        self.runner(queue=second).run()                    # the record with the turns goes on in the other window
        self.assertEqual(second.path, first)
        self.assertEqual([turn["members"] for turn in second.turns][:len(begun)], begun)
        self.assertEqual(sorted(member for turn in second.turns for member in turn["members"]),
                         list(range(len(self.sizes))))
        self.assertTrue(json.loads(record.read_text(encoding="utf-8"))["abandoned"])
        self.assertIsNone(self.reopened())                 # and nothing is asked about when it is over

    def test_an_analysis_closed_in_another_window_does_not_run_here(self):
        other = self.reopened()
        other.abandon()                                    # "start it anew" there, not planned yet
        with self.assertRaisesRegex(TurnsError, "closed in another window"):
            self.runner().run()
        self.assertEqual((self.controller.jobs, self.controller.calls), ({}, []))
        anew = TurnQueue.create(self.root, self.spec, self.output, self.samples())
        self.runner().run()                                # planned there meanwhile: this window goes on with that one
        self.assertEqual(self.queue.path, anew.path)
        self.assertTrue(self.queue.data["finished"])
        with other.held(), self.assertRaisesRegex(JobError, "already owned"):
            anew.abandon()                                 # one that runs is not closed


class QueueTests(unittest.TestCase):
    def test_a_record_that_cannot_be_read_is_not_passed_over(self):
        # the analysis would have begun anew without a word
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            reads = root / "r.fq"
            reads.write_text("@r\nA\n+\nI\n", encoding="utf-8")
            spec = JobSpec(engine_build_id="b", database_root="db", input1=str(reads), input2=None,
                           profile=KaijuProfile(), memory_budget_mb=1024, mode="mem_replay")
            samples = [{"r1": str(reads), "r2": None, "label": "r"}]
            begun = TurnQueue.create(root, spec, "", samples)
            begun.begin([0])
            begun.path.with_name("20000101-000000-000000.json").write_text("{", encoding="utf-8")
            TurnQueue.create(root, spec, "", samples)          # a second window planned it too and was refused
            self.assertEqual(TurnQueue.unfinished(root, spec, "").path, begun.path)
            with patch.object(Path, "read_text", side_effect=PermissionError(13, "in use")):
                with self.assertRaises(OSError):
                    TurnQueue.unfinished(root, spec, "")

    def test_steps_go_forward_only_and_the_record_is_found_by_its_settings(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            reads = root / "r.fq"
            reads.write_text("@r\nA\n+\nI\n", encoding="utf-8")
            spec = JobSpec(engine_build_id="b", database_root="db", input1=str(reads), input2=None,
                           profile=KaijuProfile(), memory_budget_mb=1024, mode="mem_replay")
            queue = TurnQueue.create(root, spec, "", [{"r1": str(reads), "r2": None, "label": "r"}])
            turn = queue.begin([0])
            self.assertEqual(turn["step"], STEPS[0])
            with self.assertRaises(ValueError):
                queue.begin([0])                                  # a sample is in one turn only
            queue.step(turn, "created", run_id="run1")
            with self.assertRaises(ValueError):
                queue.step(turn, "creating")
            self.assertIsNotNone(TurnQueue.unfinished(root, spec, ""))
            self.assertIsNone(TurnQueue.unfinished(root, spec, "D:\\other"))
            queue.abandon()
            self.assertIsNone(TurnQueue.unfinished(root, spec, ""))

    def test_a_turn_kept_only_in_its_folder_ends_when_the_windows_copy_is_gone(self):
        # only with a chosen folder; a record without the field (build 8's) ends at released
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            reads = root / "r.fq"
            reads.write_text("@r\nA\n+\nI\n", encoding="utf-8")
            spec = JobSpec(engine_build_id="b", database_root="db", input1=str(reads), input2=None,
                           profile=KaijuProfile(), memory_budget_mb=1024, mode="mem_replay")
            samples = [{"r1": str(reads), "r2": None, "label": "r"}]
            with self.assertRaisesRegex(ValueError, "Only a turn saved to a chosen folder"):
                TurnQueue.create(root, spec, "", samples, moves=True)
            queue = TurnQueue.create(root / "a", spec, "D:\\out", samples, moves=True)
            self.assertEqual((queue.moves, queue.last_step), (True, "moved"))
            turn = queue.begin([0])
            queue.step(turn, "released", run_id="run1")
            self.assertEqual((queue.done(), queue.open_turn()), ([], turn))      # not over yet
            queue.step(turn, "moved")
            self.assertEqual((queue.done(), queue.open_turn()), ([0], None))
            again = TurnQueue.unfinished(root / "a", spec, "D:\\out")
            self.assertEqual(again.last_step, "moved")                          # kept in the record
            plain = TurnQueue.create(root / "b", spec, "D:\\out", samples)
            self.assertEqual((plain.moves, plain.last_step), (False, "released"))
            turn = plain.begin([0])
            with self.assertRaisesRegex(ValueError, "forward only"):
                plain.step(turn, "moved")
            plain.step(turn, "released")
            self.assertEqual((plain.done(), plain.open_turn()), ([0], None))

    @patch("metapool.platform.native.HERE", False)
    def test_the_plan_names_every_turn_and_what_does_not_fit(self):
        plan = {"samples": [{"objects": 3}, {"objects": 7}, {"objects": 12}], "turns": [[0, 1]], "unfit": [2],
                "needs": [{"planned": 30 * 2 ** 30, "strict": 0}], "unfit_needs": [{"planned": 40 * 2 ** 30, "strict": 0}],
                "rooms": {"planned": 35 * 2 ** 30, "strict": 2 ** 40}, "drive": "G:", "copies": 1}
        text = plan_text(plan, ["a", "b", "c"], mode="greedy_replay")
        self.assertIn("Turn 1: a, b — 10 reads, about 30.0 GiB of disk.", text)
        self.assertIn("Do not fit the disk now even one at a time: c.", text)
        plan["samples"][0]["objects"] = 1_234_560
        self.assertIn("1,234,567 reads, about 30.0 GiB", plan_text(plan, ["a", "b", "c"], mode="greedy_replay"))
        self.addCleanup(i18n.set_language, i18n.language())
        i18n.set_language("ru")                # as the language writes numbers
        self.assertRegex(plan_text(plan, ["a", "b", "c"], mode="greedy_replay"), "1\u00a0234\u00a0567, .*30,0 GiB")
        i18n.set_language("en")
        self.assertIn("Drive G: holds MetaPool's Linux disk", text)
        self.assertNotIn("For MEM", text)
        self.assertIn("For MEM", plan_text(plan, ["a", "b", "c"], mode="mem_replay"))
        self.assertIn("the window keeps its results", text)
        # each turn kept only in the chosen folder; nothing of it stays on the drive of the
        # Linux disk unless that folder is there
        moved = plan_text(dict(plan, moves=True, stays=0), ["a", "b", "c"], mode="greedy_replay")
        self.assertIn("Jobs then opens the turn from that folder.", moved)
        self.assertNotIn("the window keeps its results", moved)
        self.assertNotIn("Drive G: holds MetaPool's Linux disk", moved)
        self.assertIn("Drive G: holds MetaPool's Linux disk",
                      plan_text(dict(plan, moves=True, stays=1), ["a", "b", "c"], mode="greedy_replay"))
        with patch("metapool.platform.native.HERE", True):          # MetaPool on Linux itself: no drive, no Linux disk
            here = plan_text(plan, ["a", "b", "c"], mode="greedy_replay")
        self.assertIn("stay on the disk that holds MetaPool's data", here)
        self.assertNotIn("Drive", here)
        self.assertEqual((windows_drive("g:\\Results"), windows_drive(""), windows_drive("\\\\server\\share")),
                         ("G:", None, None))


if __name__ == "__main__":
    unittest.main()
