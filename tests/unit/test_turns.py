"""Analyses in turns: counting samples and splitting them into turns that fit the disk."""
import gzip
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from metapool.runtime.input import canonicalize_samples
from metapool.runtime.turns import count_sample, fits, jsonl_bytes, need, plan_turns

GIB = 1024 ** 3


def fastq(path: Path, records, *, compress=False):
    text = "".join(f"@{name}\n{sequence}\n+\n{'I' * len(sequence)}\n" for name, sequence in records)
    if compress:
        with gzip.open(path, "wt", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
    else:
        path.write_text(text, encoding="utf-8", newline="\n")
    return path


class CountTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def samples(self):
        # headers with what json escapes (quotes, a backslash, a tab), non-ASCII text, odd lengths
        one = [(f'read{i} 1:N:0:"x"\\y\tz', "ACGT" * (i % 7 + 1) + "N" * (i % 3)) for i in range(1, 40)]
        two = [(f"read{i} 2:N:0:ПЧЕЛА", "TTGCA" * (i % 5 + 1)) for i in range(1, 40)]
        three = [(f"s3_{i}/1", "ACGTACGTAC"[: i % 10 + 1]) for i in range(1, 1200)]
        four = [(f"s3_{i}/2", "GGG" * (i % 4 + 1)) for i in range(1, 1200)]
        return [(fastq(self.root / "a1.fq.gz", one, compress=True), fastq(self.root / "a2.fq.gz", two, compress=True)),
                (fastq(self.root / "b1.fastq", three), fastq(self.root / "b2.fastq", four))]

    def written(self, samples, paired=True):
        out = self.root / ("out-" + str(len(list(self.root.iterdir()))))
        destination2 = out / "reads2.fa" if paired else None
        canonicalize_samples(samples, destination=out / "reads1.fa", metadata=out / "reads.jsonl",
                             destination2=destination2)
        fasta = (out / "reads1.fa").stat().st_size + (destination2.stat().st_size if paired else 0)
        return fasta, (out / "reads.jsonl").stat().st_size

    def test_the_count_is_what_the_job_writes_byte_for_byte(self):
        samples = self.samples()
        rows = [count_sample(first, second) for first, second in samples]
        self.assertEqual([row["objects"] for row in rows], [39, 1199])
        for chosen in ([0], [1], [0, 1], [1, 0]):
            with self.subTest(samples=chosen):
                fasta, jsonl = self.written([samples[i] for i in chosen])
                self.assertEqual(sum(rows[i]["canonical_bytes"] for i in chosen), fasta)
                self.assertEqual(jsonl_bytes([rows[i] for i in chosen]), jsonl)
        # single-end reads: header2 is null
        single = [(first, None) for first, _ in samples]
        rows = [count_sample(first) for first, _ in single]
        fasta, jsonl = self.written(single, paired=False)
        self.assertEqual(sum(row["canonical_bytes"] for row in rows), fasta)
        self.assertEqual(jsonl_bytes(rows), jsonl)
        self.assertEqual(rows[0]["input_bytes"], samples[0][0].stat().st_size)

    def test_a_sample_the_job_would_refuse_is_refused_by_the_count(self):
        first = fastq(self.root / "x1.fq", [("r1", "ACGT"), ("r2", "ACGT")])
        second = fastq(self.root / "x2.fq", [("r1", "ACGT")])
        with self.assertRaisesRegex(ValueError, "counts differ"):
            count_sample(first, second)
        # mates whose names differ and an empty sample are refused as the job refuses them
        first = fastq(self.root / "n1.fq", [("p1/1", "ACGT"), ("p2/1", "ACGT"), ("p3/1", "ACGT")])
        second = fastq(self.root / "n2.fq", [("p1/2", "ACGT"), ("q2/2", "ACGT"), ("p3/2", "ACGT")])
        with self.assertRaisesRegex(ValueError, "R1/R2 names differ at pair 2: 'p2' and 'q2'"):      # the names too
            count_sample(first, second)
        with self.assertRaisesRegex(ValueError, "R1/R2 names differ at pair 2: 'p2' and 'q2'"):
            canonicalize_samples([(first, second)], destination=self.root / "n.fa", metadata=self.root / "n.jsonl",
                                 destination2=self.root / "n2.fa")
        empty = self.root / "empty.fq"
        empty.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "no reads or read pairs"):
            count_sample(empty)
        with self.assertRaisesRegex(ValueError, "no reads or read pairs"):
            count_sample(fastq(self.root / "e1.fq.gz", [], compress=True), fastq(self.root / "e2.fq.gz", [], compress=True))

    def test_the_count_pins_the_bytes_it_read(self):
        import hashlib
        from unittest import mock
        from metapool.runtime import turns
        first, second = self.samples()[0]
        counted = count_sample(first, second)
        self.assertEqual(counted["sha256"], [hashlib.sha256(path.read_bytes()).hexdigest() for path in (first, second)])
        self.assertEqual(counted["identity"], [turns.identity(first), turns.identity(second)])
        self.assertEqual(count_sample(first)["sha256"], counted["sha256"][:1])
        # a file that changes while it is counted (its size or times differ after the hash) is refused
        real, calls = turns.identity, []

        def moving(path):
            calls.append(path)
            answer = real(path)
            return answer if len(calls) <= 2 else [answer[0] + 1] + answer[1:]
        with mock.patch.object(turns, "identity", moving):
            with self.assertRaisesRegex(ValueError, "The file changed while it was counted"):
                count_sample(first, second)


class WorkerPlanTests(unittest.TestCase):
    """wsl_worker.plan_turns: the counts (in their own processes, kept by path, size and times), the
    rooms and the copies of the results on the drive of the Linux disk."""

    def setUp(self):
        from types import SimpleNamespace
        from metapool.runtime.wsl_worker import WorkerService
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        (self.root / "linux").mkdir()
        runtime = SimpleNamespace(root=self.root / "linux", registry=None, execution_context={}, data={},
                                  fingerprint="1" * 64, manifest_hash="2" * 64, verify=lambda: None)
        self.controller = SimpleNamespace(delivery=None, greedy_native=None)
        self.service = WorkerService(runtime, controller_factory=lambda *a, **k: self.controller)
        self.files = {}
        for name, count in (("a", 30), ("b", 12)):
            for mate in (1, 2):
                path = fastq(self.root / f"{name}{mate}.fq.gz", [(f"{name}{i}/{mate}", "ACGTACGTAAC"[: i % 9 + 2])
                                                                for i in range(count)], compress=True)
                self.files[f"/mnt/x/{name}{mate}.fq.gz"] = path

    def tearDown(self):
        self.temporary.cleanup()

    def plan(self, samples, *, output_drive=None, drive="G:", **more):
        from unittest import mock
        from metapool.platform.disk import Room
        from metapool.runtime import wsl_worker

        def mapped(value):
            if value not in self.files:
                raise wsl_worker.WorkerError("Input requires a mapped local Windows drive path")
            return self.files[value]
        arguments = {"samples": [{"input1": f"/mnt/x/{name}1.fq.gz", "input2": f"/mnt/x/{name}2.fq.gz"}
                                 for name in samples],
                     "mode": "mem_replay", "database_id": "db", "engine_build_id": "engine", "memory_budget_mb": 4096,
                     **more}
        if output_drive is not None:
            arguments["output_drive"] = output_drive
        room = Room(10 ** 12, 10 ** 12, 10 ** 12, drive)
        with mock.patch.object(wsl_worker, "validate_source_path", side_effect=mapped), \
                mock.patch("metapool.platform.disk.planning_room", return_value=room), \
                mock.patch("metapool.platform.disk.room", return_value=room):
            return self.service.dispatch("plan_turns", arguments)

    def test_samples_are_counted_once_and_counted_again_when_they_change(self):
        import hashlib
        import os
        plan = self.plan(["a", "b"])
        self.assertEqual([row["objects"] for row in plan["samples"]], [30, 12])
        self.assertEqual(plan["samples"][0]["sha256"], [hashlib.sha256(self.files[f"/mnt/x/a{m}.fq.gz"].read_bytes())
                                                         .hexdigest() for m in (1, 2)])
        self.assertEqual((plan["turns"], plan["unfit"], plan["levels"], plan["copies"]), ([[0, 1]], [], False, 0))
        # kept: a sample planned again is not read again (the kept count is answered)
        cache = self.root / "linux" / "turn-counts.json"
        kept = json.loads(cache.read_text(encoding="utf-8"))
        for value in kept.values():
            value["objects"] += 1000
        cache.write_text(json.dumps(kept), encoding="utf-8")
        self.assertEqual([row["objects"] for row in self.plan(["a", "b"])["samples"]], [1030, 1012])
        # a count kept without the files' SHA-256 (an older worker's) is not used: counted again
        del kept[next(key for key in kept if "b1.fq.gz" in key)]["sha256"]
        cache.write_text(json.dumps(kept), encoding="utf-8")
        self.assertEqual([row["objects"] for row in self.plan(["a", "b"])["samples"]], [1030, 12])
        kept = json.loads(cache.read_text(encoding="utf-8"))
        kept[next(key for key in kept if "b1.fq.gz" in key)]["objects"] += 1000
        cache.write_text(json.dumps(kept), encoding="utf-8")
        self.assertEqual([row["objects"] for row in self.plan(["a", "b"])["samples"]], [1030, 1012])
        # a file whose time of change differs is counted again
        path = self.files["/mnt/x/b2.fq.gz"]
        stamp = path.stat().st_mtime_ns + 10 ** 9
        os.utime(path, ns=(stamp, stamp))
        self.assertEqual([row["objects"] for row in self.plan(["a", "b"])["samples"]], [1030, 12])

    @unittest.skipUnless(sys.platform == "linux", "processes of their own on Linux only")
    def test_the_samples_are_counted_in_processes_that_end_with_the_count(self):
        """By runtime/helpers.py, which starts Python with its own libraries."""
        from metapool.platform.process import ProcessCancelled, _naming
        from metapool.runtime import helpers
        from metapool.runtime.wsl_worker import WorkerError
        folders = []

        class Seen(helpers.Helpers):
            def __init__(self, count, setup, *, folder, **more):
                folders.append((count, folder))
                super().__init__(count, setup, folder=folder, **more)
        with patch.object(helpers, "Helpers", Seen), patch.dict(os.environ, METAPOOL_HELPERS="8"):
            self.assertEqual([row["objects"] for row in self.plan(["a", "b"])["samples"]], [30, 12])
            fastq(self.files["/mnt/x/b2.fq.gz"], [(f"z{i}/2", "ACGT") for i in range(12)], compress=True)
            fastq(self.files["/mnt/x/a2.fq.gz"], [(f"z{i}/2", "ACGT") for i in range(30)], compress=True)
            with self.assertRaisesRegex(WorkerError, r"^[ab]1\.fq\.gz: R1/R2 names differ at pair 1"):
                self.plan(["a", "b"])
            # Stop while a file gives nothing (a pipe nobody writes to): the processes are ended all the same. The other sample is
            # in order again, or it would be refused before the stop where the processes start fast
            fastq(self.files["/mnt/x/b2.fq.gz"], [(f"b{i}/2", "ACGT") for i in range(12)], compress=True)
            for name in ("wait1", "wait2"):
                os.mkfifo(self.root / (name + ".fq.gz"))
                self.files[f"/mnt/x/{name}.fq.gz"] = self.root / (name + ".fq.gz")
            self.service.operation_cancel_event = threading.Event()
            timer = threading.Timer(0.5, self.service.operation_cancel_event.set)
            timer.start()
            with patch.object(helpers, "STOP_SECONDS", 0.5), self.assertRaises(ProcessCancelled):
                self.plan(["wait", "b"])
            timer.join()
        self.assertEqual([count for count, _ in folders], [2, 2, 2])
        self.assertEqual(len({folder for _, folder in folders}), 3)
        self.assertEqual(_naming([folder for _, folder in folders]), {})
        self.assertFalse(any(folder.exists() for _, folder in folders))

    def test_the_copies_on_the_drive_of_the_linux_disk_are_counted(self):
        from pathlib import PurePosixPath
        for delivery, output, drive, copies in (("/mnt/g/MetaPool/work/wsl-client/r", None, "G:", 1),
                                                ("/mnt/g/MetaPool/work/wsl-client/r", "G:", "G:", 2),
                                                ("/mnt/g/MetaPool/work/wsl-client/r", "D:", "G:", 1),
                                                ("/mnt/d/MetaPool/work/wsl-client/r", "G:", "G:", 1),
                                                (None, None, "G:", 0), ("/mnt/g/MetaPool/work/wsl-client/r", "G:", None, 0)):
            self.controller.delivery = PurePosixPath(delivery) if delivery else None
            with self.subTest(delivery=delivery, output=output, drive=drive):
                plan = self.plan(["a"], output_drive=output, drive=drive)
                self.assertEqual((plan["copies"], plan["drive"]), (copies, drive))

    def test_a_window_copy_that_is_deleted_after_its_turn_does_not_stay(self):
        # the window keeps each turn only in the chosen folder; while the turn runs both copies
        # are written, after it only the saved one stays on the drive of the Linux disk
        from pathlib import PurePosixPath
        from metapool.runtime.wsl_worker import WorkerError
        self.controller.delivery = PurePosixPath("/mnt/g/MetaPool/work/wsl-client/r")
        for output, more, copies, stays in (("G:", {}, 2, 2), ("G:", {"window_copy": "kept"}, 2, 2),
                                            ("G:", {"window_copy": "deleted"}, 2, 1),
                                            ("D:", {"window_copy": "deleted"}, 1, 0), ("D:", {}, 1, 1)):
            with self.subTest(output=output, more=more):
                plan = self.plan(["a"], output_drive=output, **more)
                self.assertEqual((plan["copies"], plan["stays"]), (copies, stays))
        for bad in ("moved", "", 7, None):
            with self.subTest(bad=bad), self.assertRaisesRegex(WorkerError, "kept or deleted"):
                self.plan(["a"], output_drive="G:", window_copy=bad)
        # the window sends the field only to a runtime that says it reads it
        self.service.runtime.data = {"runtime_id": "r", "distribution": "d", "system": {"uid": 0}, "engine_pins": {}}
        self.assertIn("analysis_turns_v2", self.service.hello()["capabilities"])

    def test_what_the_plan_refuses(self):
        from metapool.runtime.wsl_worker import MAX_TURN_SAMPLES, WorkerError
        self.assertEqual(MAX_TURN_SAMPLES, 64)
        with self.assertRaisesRegex(WorkerError, "takes 1 to 64 samples"):
            self.plan([])
        with self.assertRaisesRegex(WorkerError, "takes 1 to 64 samples"):
            self.plan(["a"] * 65)
        for bad in ("g:", "G:\\", 7):
            with self.subTest(drive=bad), self.assertRaisesRegex(WorkerError, "Output drive must be a drive letter"):
                self.plan(["a"], output_drive=bad)
        # mates whose names differ: refused by the count, naming the file
        fastq(self.files["/mnt/x/b2.fq.gz"], [(f"z{i}/2", "ACGT") for i in range(12)], compress=True)
        with self.assertRaisesRegex(WorkerError, "b1.fq.gz: R1/R2 names differ at pair 1"):
            self.plan(["a", "b"])


def row(objects, *, per=600):
    return {"objects": objects, "paired": True, "input_bytes": objects * 350, "canonical_bytes": objects * per,
            "header_json_bytes": objects * 110, "query_length_repr_bytes": objects * 18}


def rooms(planned, strict=None):
    return {"planned": planned, "strict": planned if strict is None else strict}


class PlanTests(unittest.TestCase):
    def test_largest_first_and_as_many_as_fit_beside_them(self):
        rows = [row(1_000_000), row(3_000_000), row(800_000), row(2_500_000), row(1_200_000)]
        free = rooms(need([rows[1], rows[3]], levels=True, copies=0)["planned"])
        plan = plan_turns(rows, free, levels=True, copies=0)
        self.assertEqual(plan["unfit"], [])
        self.assertEqual(plan["turns"][0], [1, 3])                     # the two largest first
        self.assertEqual(sorted(i for turn in plan["turns"] for i in turn), list(range(5)))
        for turn in plan["turns"]:
            self.assertEqual(turn, sorted(turn))                       # the user's order inside a turn
            self.assertTrue(fits([rows[i] for i in turn], free, levels=True, copies=0))
        self.assertEqual(plan_turns(rows, free, levels=True, copies=0, most=1)["turns"],
                         [[1], [3], [4], [0], [2]])                    # a batch's limit

    def test_copies_left_on_the_drive_shrink_the_later_turns(self):
        rows = [row(1_000_000) for _ in range(6)]
        free = rooms(need(rows[:3], levels=True, copies=1)["planned"] + 2 * GIB)
        kept = plan_turns(rows, free, levels=True, copies=1)
        self.assertEqual(kept["turns"][0], [0, 1, 2])
        self.assertLess(len(kept["turns"][1]), 3)            # the first turn's copies stay on the drive
        self.assertTrue(kept["unfit"])
        none = plan_turns(rows, free, levels=True, copies=0)
        self.assertEqual(none["unfit"], [])
        self.assertEqual(sorted(i for turn in none["turns"] for i in turn), list(range(6)))

    def test_a_copy_that_does_not_stay_leaves_its_room_to_the_later_turns(self):
        # a turn needs room for all its copies while it runs; one deleted after it is not
        # taken off the room of the turns after it
        rows = [row(1_000_000) for _ in range(6)]
        free = rooms(need(rows[:3], levels=True, copies=1)["planned"] + 2 * GIB)
        kept = plan_turns(rows, free, levels=True, copies=1)
        self.assertTrue(kept["unfit"])
        self.assertEqual(plan_turns(rows, free, levels=True, copies=1, stays=1), kept)
        gone = plan_turns(rows, free, levels=True, copies=1, stays=0)
        self.assertEqual(gone, {"turns": [[0, 1, 2], [3, 4, 5]], "unfit": []})

    def test_a_sample_that_does_not_fit_alone_is_named_not_dropped(self):
        rows = [row(500_000), row(9_000_000), row(400_000)]
        free = rooms(need(rows[:1], levels=True, copies=1)["planned"] * 2)
        plan = plan_turns(rows, free, levels=True, copies=1)
        self.assertEqual(plan["unfit"], [1])
        self.assertEqual(sorted(i for turn in plan["turns"] for i in turn), [0, 2])

    def test_the_rules_are_the_jobs_own(self):
        # one implementation: the start reserve of jobs.py, the end of greedy_jobs.py
        from metapool.platform.disk import FLOOR
        from metapool.runtime import greedy_jobs as jobs
        from metapool.runtime.jobs import start_reserve
        one = row(1_000_000)
        written = one["input_bytes"] + one["canonical_bytes"] + jsonl_bytes([one])
        cost = max(one["canonical_bytes"] / one["objects"] * jobs.LEVELS_PRIOR_RATIO, 1.0)
        levels = need([one], levels=True, copies=0)
        self.assertEqual(levels["planned"], written + FLOOR + jobs.levels_need(1_000_000, 1_000_000, cost))
        self.assertEqual(need([one], levels=False, copies=0)["planned"], written + FLOOR + 1_000_000 * 4096)
        self.assertEqual(need([one], levels=True, copies=2)["planned"] - levels["planned"], 2 * 1_000_000 * 4096)
        self.assertEqual(levels["strict"], max(one["input_bytes"] + start_reserve(one["input_bytes"]), written) + FLOOR)

    def test_the_drives_own_room_can_refuse_what_the_planned_room_holds(self):
        # blocks the Linux disk holds count for the search, not for the start
        # reserve or the window's copy, which the job checks against the drive's own free space
        rows = [row(1_000_000), row(1_000_000)]
        wanted = need(rows, levels=True, copies=1)
        self.assertTrue(fits(rows, rooms(wanted["planned"], wanted["strict"]), levels=True, copies=1))
        self.assertFalse(fits(rows, rooms(10 ** 15, wanted["strict"] - 1), levels=True, copies=1))
        self.assertFalse(fits(rows, rooms(wanted["planned"] - 1, 10 ** 15), levels=True, copies=1))
        # the pair does not fit the drive's own room: two turns, the first turn's copy kept out of the second
        self.assertEqual(plan_turns(rows, rooms(10 ** 15, wanted["strict"] - 1), levels=True, copies=1),
                         {"turns": [[0], [1]], "unfit": []})
        alone = need(rows[:1], levels=True, copies=1)["strict"]
        self.assertEqual(plan_turns(rows, rooms(10 ** 15, alone + 1_000_000 * 4096 - 1), levels=True, copies=1),
                         {"turns": [[0]], "unfit": [1]})


if __name__ == "__main__":
    unittest.main()
