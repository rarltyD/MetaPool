"""Chunk cancellation/resume certification with a fake biological coordinator.

These tests certify job lifecycle boundaries, never Kaiju equivalence.
"""
from dataclasses import dataclass
import errno
import json
import os
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from metapool.core.models import KaijuProfile
from metapool.platform.process import ProcessCancelled
from metapool.runtime import greedy_jobs
from metapool.runtime.greedy_jobs import (ARTIFACTS, STUB_NODES, STUB_PROTEIN, _preparation_inputs,
                                          ARTIFACTS, collect_chunks, run_chunks)
from metapool.runtime.store import JobError


@dataclass
class Summary:
    objects: int
    classified: int
    parts: int


class GreedyChunkTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.work = self.root / "work"
        self.run = self.root / "run"
        self.work.mkdir()
        self.run.mkdir()
        (self.run / "manifest.json").write_text('{"fixed":true}\n')
        self.source = self.work / "reads.fna"
        self.source.write_text("".join(f">mp{n:012d}\nATGCGT\n" for n in range(1, 34)), newline="\n")
        self.cancelled = False
        self.events = []
        self.calls = []

        def check():
            if self.cancelled:
                raise ProcessCancelled("test owned cancellation")

        self.check = check
        self.pin = SimpleNamespace(verify=lambda: None)
        self.controller = SimpleNamespace(_check_cancelled=check, _disk_check=lambda path: None,
            _emit=lambda *args: self.events.append(args), registry=SimpleNamespace(pin=lambda id: self.pin))
        self.database = SimpleNamespace(parts=[SimpleNamespace(part_id="p1", index="1.fmi"),
                                              SimpleNamespace(part_id="p2", index="2.fmi")],
            taxonomy="nodes", verify=lambda engine, **_: None)
        self.adapter = SimpleNamespace(engine=self.pin, run_greedy_preparation=self.preparation)
        self.spec = SimpleNamespace(input2=None, engine_build_id="fixed", profile=KaijuProfile(mode="greedy"))
        self.prepared = {"objects": 33, "files": {"reads1": {"path": str(self.source)}}}
        # Two chunks (32 + 1) keep the resume boundaries small.
        chunking = patch("metapool.runtime.greedy_jobs.CHUNK_OBJECTS", 32)
        chunking.start()
        self.addCleanup(chunking.stop)

    def tearDown(self):
        self.temporary.cleanup()

    def preparation(self, **kwargs):
        self.calls.append(str(kwargs["reads"]))
        if len(self.calls) == 2 and getattr(self, "cancel_second", False):
            self.cancelled = True
            self.check()
        Path(kwargs["output"]).write_text("complete synthetic preparation\n")

    def prepare(self, source, ids, state, profile, reference, **kwargs):
        Path(state).write_text("synthetic pinned state")
        return list(ids)

    def replay(self, ids, reference, parts, adapter, destination, state_path, **kwargs):
        Path(state_path).write_text("synthetic replay state")
        Path(destination).write_text("".join(f"C\t{id}\t1\t65\n" for id in ids))
        Path(kwargs["latent_output"]).write_text("".join(json.dumps({"object_id": id, "status": "C",
            "taxid": 1, "metric": 65, "latent_score": 65, "query_length": 2.0}) + "\n" for id in ids))
        Path(kwargs["coverage_output"]).write_text("".join(json.dumps({"object_id": id, "parts": list(parts),
            "queries": 2, "part_requests": 4, "protocol": "kaiju-greedy-frontier-v1"}) + "\n" for id in ids))
        return Summary(len(ids), len(ids), len(parts))

    def execute(self):
        with patch("metapool.runtime.greedy_jobs.prepare_greedy", side_effect=self.prepare), \
             patch("metapool.runtime.greedy_jobs.run_greedy_parts", side_effect=self.replay):
            return run_chunks(self.controller, "owned", self.run, self.work, {}, self.spec,
                              self.database, None, self.adapter, self.prepared)

    def test_stop_reuses_only_all_parts_finished_chunk_and_restarts_incomplete(self):
        self.cancel_second = True
        with self.assertRaises(ProcessCancelled):
            self.execute()
        chunks = self.work / "greedy-chunks"
        checkpoint = chunks / "000000000001" / "checkpoint.json"
        pin = checkpoint.read_bytes()
        self.assertTrue(checkpoint.is_file())
        self.assertFalse((chunks / "000000000033" / "checkpoint.json").exists())
        self.assertTrue(all(event[2] == 0 for event in self.events))
        self.cancelled = False
        self.cancel_second = False
        result = self.execute()
        self.assertEqual((result.objects, result.classified, result.parts), (33, 33, 2))
        self.assertEqual(checkpoint.read_bytes(), pin)
        self.assertEqual(len(self.calls), 3)
        before = len(self.calls)
        self.execute()
        self.assertEqual(len(self.calls), before)
        destination = self.root / "results"
        destination.mkdir()
        collect_chunks(result, destination, self.check)
        self.assertEqual(len((destination / "classification.tsv").read_text().splitlines()), 33)

    def test_a_chunk_changed_after_it_was_certified_does_not_enter_the_result(self):
        """The result gets the bytes a chunk was sealed with; a published chunk read again here (a disk that
        wrote it wrongly, another hand) stops the job, as a resume's own check of the chunk does."""
        result = self.execute()
        destination = self.root / "results"
        destination.mkdir()
        published = self.work / "greedy-chunks" / f"{result.firsts[0]:012d}" / "classification.tsv"
        sealed = published.read_bytes()
        published.write_bytes(sealed.replace(b"C\t", b"U\t", 1))       # one row of this chunk says something else
        with self.assertRaises(JobError) as refused:
            collect_chunks(result, destination, self.check)
        self.assertIn("changed after the chunk was certified", str(refused.exception))
        for name in ARTIFACTS:
            (destination / name).unlink(missing_ok=True)
        published.write_bytes(sealed)                                       # the bytes back: collected as before
        collect_chunks(result, destination, self.check)
        self.assertEqual(len((destination / "classification.tsv").read_text().splitlines()), 33)

    def test_long_reads_make_smaller_chunks_and_every_object_is_collected_in_order(self):
        # 60 kb reads (Nanopore-like) cut chunks at CHUNK_SEQUENCE_BYTES
        # (two reads each); a 300 kb read is a chunk of its own; short reads pack up.
        lengths = [60_000] * 5 + [300_000] + [6] * 27
        self.source.write_text("".join(f">mp{n:012d}\n{'A' * size}\n" for n, size in enumerate(lengths, 1)),
                               newline="\n")
        result = self.execute()
        self.assertEqual(result.firsts, (1, 3, 5, 6, 7))
        # a published chunk no longer keeps the reads it was made from, so the
        # sizes come from the checkpoint it does keep.
        checkpoints = [json.loads((self.work / "greedy-chunks" / f"{first:012d}" / "checkpoint.json")
                                  .read_text(encoding="utf-8")) for first in result.firsts]
        self.assertEqual([entry["objects"] for entry in checkpoints], [2, 2, 1, 1, 27])
        self.assertEqual([entry["last"] - entry["first"] + 1 for entry in checkpoints], [2, 2, 1, 1, 27])
        destination = self.root / "results"
        destination.mkdir()
        collect_chunks(result, destination, self.check)
        names = [line.split("\t")[1] for line in (destination / "classification.tsv").read_text().splitlines()]
        self.assertEqual(names, [f"mp{n:012d}" for n in range(1, 34)])
        before = len(self.calls)
        self.assertEqual(self.execute().firsts, result.firsts)  # resume finds the same chunks
        self.assertEqual(len(self.calls), before)

    def test_a_published_chunk_keeps_only_what_is_read_from_it_again(self):
        # measured on real 2x250 reads: a whole chunk is 38.9 KB per read pair, and 99 % of
        # it is the preparation it was made from, which nothing reads once the chunk is
        # published. Kept, it would fill the disk.
        result = self.execute()
        folder = self.work / "greedy-chunks" / f"{result.firsts[0]:012d}"
        self.assertEqual(sorted(path.name for path in folder.iterdir()),
                         sorted([*ARTIFACTS, "checkpoint.json"]))
        checkpoint = json.loads((folder / "checkpoint.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(checkpoint["files"]), sorted(ARTIFACTS))
        self.assertGreater(checkpoint["dropped"]["files"], 0)
        self.assertGreater(checkpoint["dropped"]["bytes"], 0)
        # the chunk is still a checkpoint: a resume accepts it and runs no new query
        before = len(self.calls)
        self.assertEqual(self.execute().firsts, result.firsts)
        self.assertEqual(len(self.calls), before)
        # and the answer is still gathered from it
        destination = self.root / "results"
        destination.mkdir()
        collect_chunks(result, destination, self.check)
        self.assertTrue((destination / ARTIFACTS[0]).read_text().strip())

    def test_more_mismatches_than_the_levels_search_names_is_refused(self):
        """Greedy by levels names every stage before the first read is searched (A, then B and T per mismatch),
        and so does mpgreedy's planner: a profile asking for millions of them would take the memory of the job
        instead of saying what is wrong."""
        from metapool.runtime import greedy_jobs as jobs
        self.spec.profile = KaijuProfile(mode="greedy", mismatches=jobs.LEVELS_MAX_MISMATCHES + 1)
        with self.assertRaises(JobError) as refused:
            self.levels(lambda *a, **k: None)
        self.assertIn(f"up to {jobs.LEVELS_MAX_MISMATCHES} mismatches", str(refused.exception))
        self.assertEqual(self.calls, [])                        # nothing prepared, nothing searched
        self.spec.profile = KaijuProfile(mode="greedy", mismatches=jobs.LEVELS_MAX_MISMATCHES)
        self.assertEqual(self.execute().objects, 33)             # as many as it searches is searched

    def levels(self, passes):
        """run_chunks in Greedy by levels, the passes (`_run_levels`, which needs mpgreedy)
        replaced by `passes`."""
        from metapool.runtime import greedy_jobs as jobs

        def write_input(chunk, path, reference, check=None, shared_tables=False):
            Path(path).write_text("".join(f"{ident}\n" for ident in chunk))
            return SimpleNamespace(path=str(path))

        with patch("metapool.runtime.greedy_jobs.prepare_greedy", side_effect=self.prepare), \
                patch("metapool.runtime.greedy_jobs.native_supported", return_value=True), \
                patch("metapool.results.greedy_levels.levels_supported", return_value=True), \
                patch("metapool.results.greedy_levels.tables_shared", return_value=False), \
                patch.object(jobs.NativeCoordinator, "write_input", staticmethod(write_input)), \
                patch.object(jobs, "_run_levels", side_effect=passes):
            return run_chunks(self.controller, "owned", self.run, self.work, {}, self.spec,
                              self.database, None, self.adapter, self.prepared)

    def passes(self, groups, stop_at=None, cuts=None):
        """A stand-in for the level passes: answers and publishes every chunk of its group,
        as `_run_levels` does, and records which chunks each group had. `cuts`: {call: chunks}, the
        group of that call is cut to its first chunks, as `_run_levels.hold` does."""
        from metapool.runtime import greedy_jobs as jobs
        chunks = self.work / "greedy-chunks"

        def run(controller, run_id, run, work, spec, database, reference, adapter, package, parts, todo, check,
                sizing):
            firsts = [first for first, *_ in todo]
            groups.append(firsts)
            # what came before this group is published, what comes after is not prepared yet
            self.assertTrue(all((chunks / f"{n:012d}" / "checkpoint.json").is_file()
                                for n in range(1, firsts[0], 4)))
            self.assertTrue(cuts or not any(path.name.endswith(".partial") and int(path.name[:12]) > firsts[-1]
                                            for path in chunks.iterdir()))
            if cuts and len(groups) in cuts:
                kept = cuts[len(groups)]
                reads = sum(last - first + 1 for first, last, *_ in todo[:kept])
                sizing.cut(reads, kept, 7 * 1024 ** 3)
                sizing.recount(0, reads)
                raise jobs.LevelsCut(kept)
            if stop_at is not None and len(groups) == stop_at:
                raise ProcessCancelled("stopped in the passes")
            summaries = []
            for first, last, temporary, identity, chunk in todo:
                ids = [f"mp{n:012d}" for n in range(first, last + 1)]
                summaries.append(self.replay(
                    ids, None, parts, adapter, temporary / ARTIFACTS[0], temporary / "replay.sqlite",
                    latent_output=temporary / ARTIFACTS[1], coverage_output=temporary / ARTIFACTS[2]))
                Path(chunk.path).unlink()
            return jobs._publish_chunks(controller, run_id, run, work, spec, database, reference, adapter, parts, todo,
                                        summaries, check, sizing)
        return run

    def test_a_levels_job_runs_in_groups_each_published_before_the_next(self):
        # the passes keep every request of their chunks until the final replay — on
        # a real database ~75 KB per read pair, so ten samples could never fit at once. A
        # job is searched in groups: each is prepared, searched, replayed and published
        # before the next one is even prepared.
        groups = []
        with patch("metapool.runtime.greedy_jobs.CHUNK_OBJECTS", 4), \
                patch.dict(os.environ, {"METAPOOL_GREEDY_LEVELS_GROUP": "10"}):
            result = self.levels(self.passes(groups))
        # chunks of 4 reads; a group closes with the chunk that reaches 10 reads
        self.assertEqual(groups, [[1, 5, 9], [13, 17, 21], [25, 29, 33]])
        self.assertEqual((result.objects, result.classified), (33, 33))
        self.assertEqual(result.firsts, (1, 5, 9, 13, 17, 21, 25, 29, 33))
        destination = self.root / "results"
        destination.mkdir()
        collect_chunks(result, destination, self.check)
        names = [line.split("\t")[1] for line in (destination / "classification.tsv").read_text().splitlines()]
        self.assertEqual(names, [f"mp{n:012d}" for n in range(1, 34)])
        # the plan of the last group is gone with it; what a group cost is kept for a resume
        self.assertFalse((self.work / "greedy-levels-group.json").exists())
        self.assertTrue((self.work / "greedy-levels-cost.json").is_file())
        self.assertTrue(any("in groups of up to 10 reads" in event[-1] for event in self.events))

    def test_a_group_the_disk_cannot_hold_goes_on_smaller_and_its_other_chunks_open_the_next(self):
        # the group of 1, 5, 9 is cut to its first chunk; 5 and 9 are kept as they were prepared
        groups = []
        with patch("metapool.runtime.greedy_jobs.CHUNK_OBJECTS", 4), \
                patch.dict(os.environ, {"METAPOOL_GREEDY_LEVELS_GROUP": "10"}):
            result = self.levels(self.passes(groups, cuts={1: 1, 4: 1}))
        self.assertEqual(groups, [[1, 5, 9], [1], [5, 9, 13], [17, 21, 25], [17], [21, 25, 29], [33]])
        self.assertEqual((result.objects, result.classified), (33, 33))
        self.assertEqual(len(self.calls), 9)                     # no chunk was prepared twice
        self.assertFalse(any(path.name.endswith(".partial") for path in (self.work / "greedy-chunks").iterdir()))
        said = [event[-1] for event in self.events if "it goes on with its first" in event[-1]]
        self.assertEqual(len(said), 2)
        self.assertIn("would still write about 7.0 GiB", said[0])
        self.assertIn("its first 4 reads, the other 8 open the next group", said[0])
        destination = self.root / "results"
        destination.mkdir()
        collect_chunks(result, destination, self.check)
        names = [line.split("\t")[1] for line in (destination / "classification.tsv").read_text().splitlines()]
        self.assertEqual(names, [f"mp{n:012d}" for n in range(1, 34)])

    def test_the_last_group_may_be_cut_too_and_what_it_leaves_is_searched(self):
        groups = []
        with patch("metapool.runtime.greedy_jobs.CHUNK_OBJECTS", 4), \
                patch.dict(os.environ, {"METAPOOL_GREEDY_LEVELS_GROUP": "100"}):
            result = self.levels(self.passes(groups, cuts={1: 5, 2: 2, 4: 6}))
        every = list(range(1, 34, 4))
        self.assertEqual(groups, [every, every[:5], every[:2], every[2:], every[2:8], every[8:]])
        self.assertEqual((result.objects, result.classified, len(self.calls)), (33, 33, 9))

    def test_a_group_stopped_after_a_cut_resumes_as_the_smaller_one(self):
        from metapool.platform.disk import Room
        from metapool.runtime import greedy_jobs as jobs

        class Sampler:
            def __init__(self, path, held=0, every=0.25):
                pass

            def close(self):
                return 0
        groups = []
        with patch.object(jobs, "CHUNK_OBJECTS", 4), patch.object(jobs, "MIN_GROUP_OBJECTS", 4), \
                patch.object(jobs, "_FreeSampler", Sampler), \
                patch.object(jobs, "planning_room", return_value=Room(10 ** 15, 10 ** 15)):
            with self.assertRaises(ProcessCancelled):
                self.levels(self.passes(groups, stop_at=2, cuts={1: 2}))
            self.assertEqual(groups, [list(range(1, 34, 4)), [1, 5]])
            self.assertEqual(json.loads((self.work / "greedy-levels-group.json").read_text()), {"first": 1, "take": 8, "chunks": 2})
            groups.clear()
            self.calls.clear()
            result = self.levels(self.passes(groups))
        self.assertEqual(groups, [[1, 5], list(range(9, 34, 4))])
        self.assertEqual((result.objects, result.classified, len(self.calls)), (33, 33, 9))

    def test_what_a_cut_group_costs_is_counted_for_the_reads_that_go_on(self):
        from metapool.platform.disk import FLOOR, Room
        from metapool.runtime import greedy_jobs as jobs
        samplers = []

        class Sampler:
            def __init__(self, path, held=0, every=0.25):
                self.held = held
                samplers.append(self)

            def close(self):
                return self.held + 1_000
        controller = SimpleNamespace(_emit=lambda *a: None, _disk_guard=None)
        free = FLOOR + 10 ** 14
        with patch.object(jobs, "_FreeSampler", Sampler), \
                patch.object(jobs, "planning_room", return_value=Room(free, free)):
            groups = jobs._LevelGroups(controller, "run", self.work, 1_000_000, 534_000_000)
            # chunks a cut group left prepared count as far as the group takes them
            with patch.dict(os.environ, {"METAPOOL_GREEDY_LEVELS_GROUP": "600"}):
                self.assertEqual(groups.begin(1, [(256, 10), (256, 20), (256, 40), (256, 80)]), 600)
            self.assertEqual(samplers[-1].held, 70)

            def search():
                groups.cut(256, 1, 5)
                groups.recount(24_600, 256)
                return 3
            self.assertEqual(groups.run(search, 768 - 168), 3)
        self.assertEqual([sampler.held for sampler in samplers], [70, 24_600])
        self.assertAlmostEqual(groups.measured, 25_600 / 256)    # not over the reads left out

    def test_a_disk_full_while_a_group_is_cut_is_charged_to_all_its_reads(self):
        # the passes on disk are still the whole group's; over the reads that were to go on alone the
        # cost came out several times too high, and a later group smaller than the disk allows
        from metapool.platform.disk import FLOOR, Room
        from metapool.runtime import greedy_jobs as jobs

        class Sampler:
            def __init__(self, path, held=0, every=0.25):
                pass

            def close(self):
                return 10 ** 15
        controller = SimpleNamespace(_emit=lambda *a: None, _disk_guard=None)
        free = FLOOR + 6 * 10 ** 14
        with patch.object(jobs, "_FreeSampler", Sampler), \
                patch.object(jobs, "planning_room", return_value=Room(free, free)):
            groups = jobs._LevelGroups(controller, "run", self.work, 1_000_000, 534_000_000)
            with patch.dict(os.environ, {"METAPOOL_GREEDY_LEVELS_GROUP": "600"}):
                groups.begin(1)

            def search():
                groups.cut(256, 1, 5)
                raise OSError(errno.ENOSPC, "no space")
            with self.assertRaises(OSError):
                groups.run(search, 600)
        self.assertAlmostEqual(groups.measured, 10 ** 15 / 600)
        self.assertEqual(groups.at_most, 300)
        self.assertFalse((self.work / "greedy-levels-group.json").exists())

    def test_what_a_read_cost_before_the_cut_is_not_forgotten(self):
        # the fullest moment of a pass before the cut comes again in the next group
        from metapool.platform.disk import FLOOR, Room
        from metapool.runtime import greedy_jobs as jobs
        used = iter([60_000, 1_000])

        class Sampler:
            def __init__(self, path, held=0, every=0.25):
                pass

            def close(self):
                return next(used)
        controller = SimpleNamespace(_emit=lambda *a: None, _disk_guard=None)
        free = FLOOR + 10 ** 14
        with patch.object(jobs, "_FreeSampler", Sampler), \
                patch.object(jobs, "planning_room", return_value=Room(free, free)), \
                patch.dict(os.environ, {"METAPOOL_GREEDY_LEVELS_GROUP": "600"}):
            groups = jobs._LevelGroups(controller, "run", self.work, 1_000_000, 534_000_000)
            groups.begin(1)
            groups.run(lambda: (groups.cut(256, 1, 5), groups.recount(0, 256)), 600)
        self.assertAlmostEqual(groups.measured, 100.0)  # 60,000 bytes of 600 reads, not 1,000 of 256

    def test_a_cut_stopped_in_the_middle_leaves_no_passes_of_the_larger_group(self):
        # the plan says the smaller group, identity.json (written last) still names all the chunks:
        # those passes serve nobody, and counted as the smaller group's they could refuse the job for good
        from metapool.platform.disk import FLOOR, Room
        from metapool.runtime import greedy_jobs as jobs
        held = []

        class Sampler:
            def __init__(self, path, held_bytes=0, every=0.25):
                held.append(held_bytes)

            def close(self):
                return held[-1]
        controller = SimpleNamespace(_emit=lambda *a: None, _disk_guard=None)
        folder, plan = self.work / "greedy-levels", self.work / "greedy-levels-group.json"
        free = FLOOR + 10 ** 14
        for chunks, stays in ((3, False), (1, True)):
            with self.subTest(chunks=chunks), patch.object(jobs, "_FreeSampler", Sampler), \
                    patch.object(jobs, "planning_room", return_value=Room(free, free)):
                folder.mkdir()
                (folder / "identity.json").write_text(json.dumps({"chunks": [["x", "y"]] * chunks}))
                (folder / "A.fold").write_bytes(b"0" * 5_000)
                plan.write_text(json.dumps({"first": 1, "take": 256, "chunks": 1}))
                groups = jobs._LevelGroups(controller, "run", self.work, 1_000_000, 534_000_000)
                self.assertEqual(groups.begin(1), 256)  # the group the cut planned, either way
                self.assertEqual(folder.exists(), stays)
                self.assertEqual(held[-1] >= 5_000, stays)
                groups.abandon(ProcessCancelled("stopped"))
        jobs._drop_levels(self.work)

    def test_every_prepared_chunk_a_group_takes_brings_its_own_room(self):
        # 200,000 prepared reads of 7,000 bytes each, 10,000 expected a read, room for the other 3,000
        # of each: one group, where crediting only the chunks of a first guess gave about half
        from metapool.platform.disk import FLOOR, Room
        from metapool.runtime import greedy_jobs as jobs
        controller = SimpleNamespace(_emit=lambda *a: None, _disk_guard=None)
        objects = 256 * 800
        with patch.object(jobs, "_FreeSampler", lambda *a, **k: SimpleNamespace(close=lambda: 0)), \
                patch.object(jobs, "planning_room", return_value=Room(FLOOR + 3_100 * objects, FLOOR + 3_100 * objects)):
            groups = jobs._LevelGroups(controller, "run", self.work, objects, objects)
            groups.measured = 10_000 / jobs.LEVELS_COST_MARGIN
            self.assertEqual(groups.begin(1, [(256, 256 * 7_000)] * 800), objects)

    def test_chunks_left_prepared_by_a_cut_group_are_not_missing_room(self):
        # their inputs are on the disk, but go with the group that takes them: a job admitted at its start is not
        # refused at the next group because of them, and that group is sized as if it prepared them itself
        from metapool.platform.disk import FLOOR, Room
        from metapool.runtime import greedy_jobs as jobs

        class Sampler:
            def __init__(self, path, held=0, every=0.25):
                pass

            def close(self):
                return 0
        controller = SimpleNamespace(_emit=lambda *a: None, _disk_guard=None)
        objects, chunk = 10_000_000, jobs.CHUNK_OBJECTS
        with patch.object(jobs, "_FreeSampler", Sampler):
            groups = jobs._LevelGroups(controller, "run", self.work, objects, 5_340_000_000)
            per_read = groups.expected()
            left = [(256, 256 * 1000)] * 20_000                  # 5,120,000 reads prepared, 1,000 bytes each

            def begin(free, prepared):
                (self.work / "greedy-levels-group.json").unlink(missing_ok=True)
                with patch.object(jobs, "planning_room", return_value=Room(free, free)):
                    return groups.begin(1, prepared)
            need = jobs.levels_need(objects, objects, groups.cost())
            with self.assertRaises(JobError):
                begin(FLOOR + need - 5_120_000_000, [])
            begin(FLOOR + need - 5_120_000_000, left)
            with self.assertRaises(JobError):
                begin(FLOOR + need - 5_120_000_001, left)
            plain = begin(FLOOR + 5_000_000 * int(per_read), [])
            self.assertEqual(plain, 5_000_000 - chunk)
            # room for 5,000,000 reads, and the group takes all the reads prepared: their inputs are its own
            self.assertAlmostEqual(begin(FLOOR + 5_000_000 * int(per_read), left),
                                   int((5_000_000 * per_read + 5_120_000 * 1000) / per_read) - chunk, delta=1)

    def test_a_group_goes_on_whole_while_the_disk_holds_it(self):
        from metapool.platform.disk import FLOOR, Room
        from metapool.runtime import greedy_jobs as jobs
        messages = []
        controller = SimpleNamespace(_emit=lambda *a: messages.append(a[-1]), _disk_guard=None,
                                     delivery=Path("/mnt/g/MetaPool/work/wsl-client/runtime"))
        inputs, reads = [100] * 1000, [256] * 1000
        with patch.object(jobs, "volume_of", lambda path: "G:"):
            groups = jobs._LevelGroups(controller, "run", self.work, 256_000, 1)
            copy = 256_000 * jobs.RESULTS_PER_OBJECT           # the window's copy stays off the room
            space = Room(FLOOR + 9_000, FLOOR + 9_000, FLOOR + copy + 5_000, "G:")
            with patch.object(jobs, "planning_room", return_value=space):
                self.assertEqual(groups.room_left(), 5_000)
                self.assertEqual(groups.fit("2B", inputs, reads, 0, 5_000), 1000)
                self.assertEqual(groups.fit("2B", inputs, reads, 0, 10_000), 475)          # 95 % of a half
                self.assertEqual(groups.fit("2B", inputs, reads, 0, 1_000_000), 391)       # 100,000 reads at least
                with patch.dict(os.environ, {"METAPOOL_GREEDY_LEVELS_CUT": "2B:1000"}):    # checks
                    self.assertEqual(groups.fit("1T", inputs, reads, 0, 10_000), 1000)
                    self.assertEqual(groups.fit("2B", inputs, reads, 0, 1), 4)
                    self.assertEqual(groups.fit("2B", inputs[:3], reads[:3], 0, 1), 3)
                with patch.dict(os.environ, {"METAPOOL_GREEDY_LEVELS_CUT": "2B"}), \
                        self.assertRaisesRegex(JobError, "a pass and a number of reads"):
                    groups.fit("1T", inputs, reads, 0, 1)

    def native_levels(self, refuse=()):
        """A levels job whose mpgreedy build has `prepare`; the chunks whose first object is in
        `refuse` are refused by it. Returns (result, the tool's calls, the Python's calls)."""
        from metapool.results.greedy_native import NativePrepareRefused
        from metapool.runtime import greedy_jobs as jobs
        tool_calls, python_calls = [], []
        original = self.prepare

        def native(tool, runner, preparation, first, count, path, profile, reference, *, shared_tables, check):
            tool_calls.append((Path(tool).as_posix().split("/")[-3:], Path(preparation).name, first, count,
                               Path(path).name, profile, shared_tables, runner))
            self.assertTrue(Path(preparation).is_file())  # Kaiju's rows are there when it runs
            if first in refuse:
                raise NativePrepareRefused("mpgreedy: preparation.tsv:3: Invalid native query length")
            Path(path).write_text("native input\n")
            return SimpleNamespace(path=str(path))

        def python(source, ids, state, profile, reference, **kwargs):
            ids = list(ids)
            python_calls.append(ids[0])
            return original(source, ids, state, profile, reference, **kwargs)

        self.prepare = python
        self.controller.greedy_native = SimpleNamespace(root=self.root / "tools" / "mpgreedy-v9-linux-ubuntu24-v1",
                                                        verify=lambda: None)
        self.adapter.runner = "the job's runner"
        groups = []
        with patch.object(jobs, "native_prepare", side_effect=native), \
                patch.object(jobs, "_native_fits", return_value=False):
            result = self.levels(self.passes(groups))
        return result, tool_calls, python_calls

    def test_levels_chunks_are_prepared_by_mpgreedy_when_its_build_can(self):
        result, tool_calls, python_calls = self.native_levels()
        self.assertEqual((result.objects, result.classified), (33, 33))
        self.assertEqual(python_calls, [])  # no SQLite at all
        self.assertEqual([call[2:5] for call in tool_calls],
                         [(1, 32, "levels-input.tsv"), (33, 1, "levels-input.tsv")])
        for call in tool_calls:
            self.assertEqual(call[0], ["mpgreedy-v9-linux-ubuntu24-v1", "bin", "mpgreedy"])
            self.assertEqual((call[1], call[5], call[6], call[7]),
                             ("preparation.tsv", self.spec.profile, False, "the job's runner"))
        self.assertFalse((self.run / "logs" / "greedy-native-prepare.jsonl").exists())
        destination = self.root / "results"
        destination.mkdir()
        collect_chunks(result, destination, self.check)
        self.assertEqual(len((destination / "classification.tsv").read_text().splitlines()), 33)

    def test_a_chunk_mpgreedy_refuses_is_read_by_the_python_and_noted(self):
        result, tool_calls, python_calls = self.native_levels(refuse={33})
        self.assertEqual((result.objects, result.classified), (33, 33))
        self.assertEqual([call[2] for call in tool_calls], [1, 33])
        self.assertEqual(python_calls, ["mp000000000033"])
        notes = [json.loads(line) for line in
                 (self.run / "logs" / "greedy-native-prepare.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([(note["first"], note["last"], note["read_by"]) for note in notes],
                         [(33, 33, "prepare_greedy")])
        self.assertIn("Invalid native query length", notes[0]["refused"])

    def test_an_older_mpgreedy_build_keeps_the_python_preparation(self):
        from metapool.runtime import greedy_jobs as jobs
        self.controller.greedy_native = SimpleNamespace(root=self.root / "tools" / "mpgreedy-v8-linux-ubuntu24-v1",
                                                        verify=lambda: None)
        with patch.object(jobs, "native_prepare", side_effect=AssertionError("v8 has no prepare")), \
                patch.object(jobs, "_native_fits", return_value=False):
            result = self.levels(self.passes([]))
        self.assertEqual((result.objects, result.classified), (33, 33))

    def test_a_stopped_group_resumes_as_the_same_group_and_the_published_ones_are_kept(self):
        groups = []
        with patch("metapool.runtime.greedy_jobs.CHUNK_OBJECTS", 4), \
                patch.dict(os.environ, {"METAPOOL_GREEDY_LEVELS_GROUP": "10"}):
            with self.assertRaises(ProcessCancelled):
                self.levels(self.passes(groups, stop_at=2))
            chunks = self.work / "greedy-chunks"
            published = {n: (chunks / f"{n:012d}" / "checkpoint.json").read_bytes() for n in (1, 5, 9)}
            self.assertEqual(json.loads((self.work / "greedy-levels-group.json").read_text()),
                             {"first": 13, "take": 10})
            self.assertTrue((chunks / "000000000013.partial").is_dir())
            prepared = len(self.calls)
            self.assertEqual(prepared, 6)
            # a stray partial chunk of an older attempt goes before anything is prepared
            (chunks / "000000000099.partial").mkdir()
            groups.clear()
            result = self.levels(self.passes(groups))
        self.assertEqual(groups, [[13, 17, 21], [25, 29, 33]])
        self.assertEqual((result.objects, result.classified), (33, 33))
        self.assertEqual(len(self.calls), prepared + 6)          # the first group was not prepared again
        self.assertEqual({n: (chunks / f"{n:012d}" / "checkpoint.json").read_bytes() for n in (1, 5, 9)}, published)
        self.assertFalse((chunks / "000000000099.partial").exists())

    def test_a_stop_while_a_groups_answers_are_saved_publishes_none_of_them(self):
        # published one by one, a stop among them would make the resumed group begin with another chunk, and its
        # passes, days of search on a large database, would be lost
        from metapool.runtime import greedy_jobs as jobs
        groups, sealed, seal = [], [], jobs.ChunkWork.seal

        def sealing(self_, first, *rest):
            sealed.append(first)
            if len(sealed) == 5:
                raise ProcessCancelled("stopped while the answers are saved")
            return seal(self_, first, *rest)
        chunks = self.work / "greedy-chunks"
        with patch("metapool.runtime.greedy_jobs.CHUNK_OBJECTS", 4), \
                patch.dict(os.environ, {"METAPOOL_GREEDY_LEVELS_GROUP": "10"}):
            with patch.object(jobs.ChunkWork, "seal", sealing), self.assertRaises(ProcessCancelled):
                self.levels(self.passes(groups))
            self.assertEqual(sealed, [1, 5, 9, 13, 17])       # the first group whole, then two chunks of the second
            self.assertEqual(sorted(path.name for path in chunks.iterdir()),
                             ["000000000001", "000000000005", "000000000009",
                              "000000000013.partial", "000000000017.partial", "000000000021.partial"])
            self.assertEqual(json.loads((self.work / "greedy-levels-group.json").read_text()), {"first": 13, "take": 10})
            groups.clear()
            result = self.levels(self.passes(groups))
        self.assertEqual(groups, [[13, 17, 21], [25, 29, 33]])  # the same group again, so its passes serve it
        self.assertEqual((result.objects, result.classified), (33, 33))

    def test_a_disk_filled_while_a_groups_answers_are_saved_keeps_its_passes_once(self):
        # found by check_helpers.py --cases full. A group the disk stopped is planned smaller and searched anew;
        # one whose search was done lost all of it to whatever filled the disk while its answers were saved
        from metapool.runtime import greedy_jobs as jobs
        groups, seal, full = [], jobs.ChunkWork.seal, [13]
        plan, passes = self.work / "greedy-levels-group.json", self.work / "greedy-levels"

        def sealing(self_, first, *rest):
            if first in full:
                raise OSError(errno.ENOSPC, "No space left on device")
            return seal(self_, first, *rest)
        answer = self.passes(groups)

        def searching(*arguments):
            passes.mkdir(exist_ok=True)
            found.append((passes / "1B.fold").is_file())
            (passes / "1B.fold").write_text("days of search")
            classified = answer(*arguments)
            shutil.rmtree(passes)
            return classified
        found = []
        with patch("metapool.runtime.greedy_jobs.CHUNK_OBJECTS", 4), patch.object(jobs.ChunkWork, "seal", sealing), \
                patch.dict(os.environ, {"METAPOOL_GREEDY_LEVELS_GROUP": "10"}):
            for expected in ({"first": 13, "take": 10, "spared": True}, None):
                with self.assertRaises(OSError):
                    self.levels(searching)
                self.assertEqual(json.loads(plan.read_text()) if plan.exists() else None, expected)
            self.assertEqual((groups, found), ([[1, 5, 9], [13, 17, 21], [13, 17, 21]], [False, False, True]))
            self.assertEqual(json.loads((self.work / "greedy-levels-cost.json").read_text())["at_most"], 5)
            full.clear()
            result = self.levels(searching)
        self.assertEqual((groups[3:], found[3:]), ([[13, 17, 21], [25, 29, 33]], [False, False]))
        self.assertEqual((result.objects, result.classified), (33, 33))

    def test_a_group_the_guard_stopped_is_spared_only_when_its_search_was_done(self):
        from metapool.platform.disk import GIB, Room
        from metapool.runtime import greedy_jobs as jobs
        guard = SimpleNamespace(low=None)
        controller = SimpleNamespace(_emit=lambda *a: None, _disk_guard=guard)
        plan = self.work / "greedy-levels-group.json"

        def stopped(groups, done):
            if done:
                groups.searched()
            guard.low = Room(3 * GIB, 3 * GIB)               # the guard stops the job as the Stop button does
            raise ProcessCancelled("stopped")
        with patch.object(jobs, "planning_room", return_value=Room(10 ** 15, 10 ** 15)):
            for done, kept in ((True, True), (True, False), (False, False), (True, True)):
                with self.subTest(done=done, kept=kept):
                    guard.low = None
                    groups = jobs._LevelGroups(controller, "run", self.work, 1_000_000, 534_000_000)
                    taken = groups.begin(1)
                    with self.assertRaises(ProcessCancelled):
                        groups.run(lambda: stopped(groups, done), taken)
                    self.assertEqual(plan.exists(), kept)

    def test_an_answer_that_does_not_fit_its_chunk_publishes_nothing_of_the_group(self):
        from metapool.runtime import greedy_jobs as jobs

        def passes(controller, run_id, run, work, spec, database, reference, adapter, package, parts, todo, check, sizing):
            summaries = []
            for first, last, temporary, identity, chunk in todo:
                ids = [f"mp{n:012d}" for n in range(first, last + 1)]
                summaries.append(self.replay(
                    ids, None, parts, adapter, temporary / ARTIFACTS[0], temporary / "replay.sqlite",
                    latent_output=temporary / ARTIFACTS[1], coverage_output=temporary / ARTIFACTS[2]))
            summaries[-1].classified -= 1
            return jobs._publish_chunks(controller, run_id, run, work, spec, database, reference, adapter, parts, todo,
                                        summaries, check, sizing)
        with patch("metapool.runtime.greedy_jobs.CHUNK_OBJECTS", 4), \
                patch.dict(os.environ, {"METAPOOL_GREEDY_LEVELS_GROUP": "10"}), \
                self.assertRaisesRegex(JobError, "summary/coverage disagrees"):
            self.levels(passes)
        self.assertTrue(all(path.name.endswith(".partial") for path in (self.work / "greedy-chunks").iterdir()))

    def test_the_state_and_the_disk_are_not_asked_for_every_chunk(self):
        # each message writes the state through to the disk, each look at the room asks two drives
        from metapool.runtime import greedy_jobs as jobs
        looks = []
        self.controller._disk_check = lambda path: looks.append(path)
        # by levels: one message a chunk, and one look before a group is published; one by one: two messages (the last
        # is always shown) and a look before each publication
        for levels, seconds, said, looked in ((True, 0.0, 9, 9 + 1), (True, 1000.0, 1, 1 + 1), (False, 0.0, 18, 9 + 9),
                                              (False, 1000.0, 2, 1 + 9)):
            with self.subTest(levels=levels, seconds=seconds), tempfile.TemporaryDirectory() as folder:
                self.work, self.run = Path(folder) / "work", Path(folder) / "run"
                self.work.mkdir()
                self.run.mkdir()
                (self.run / "manifest.json").write_text('{"fixed":true}\n')
                self.events.clear()
                looks.clear()
                with patch("metapool.runtime.greedy_jobs.CHUNK_OBJECTS", 4), patch.object(jobs, "SHOW_SECONDS", seconds):
                    self.levels(self.passes([])) if levels else self.execute()
                told = [event[-1] for event in self.events if event[-1].startswith("Greedy: ")]
                self.assertEqual((len(told), len(looks)), (said, looked))
                self.assertEqual(told[0], "Greedy: objects 1–4 of 33; querying all parts")
                if not levels:
                    self.assertEqual(told[-1], "Greedy: 33 of 33 objects checked against all 2 parts")

    def test_only_a_real_job_gives_its_chunks_to_helper_processes(self):
        from metapool.runtime import helpers
        from metapool.runtime.greedy_jobs import chunk_workers
        with patch.dict(os.environ, {"METAPOOL_HELPERS": "4"}), patch.object(helpers.sys, "platform", "linux"), \
                patch.object(helpers, "start", side_effect=AssertionError("no helper")):
            workers = chunk_workers(self.controller, "owned", self.run, self.work, self.spec, self.database, None,
                                    self.adapter, dict(parts={}, profile=self.spec.profile), 1000, self.check)
        self.assertIsInstance(workers, helpers.Here)

    def test_helpers_share_the_jobs_processors_and_memory_and_read_no_database_again(self):
        # a helper is told the digests of the pinned files; where they are not known (a file system that keeps no
        # identity of a file), each would read hundreds of GB for itself: the work is done in one process then
        from metapool.runtime import greedy_jobs as jobs, helpers
        looked, started = [], []

        class Files:
            def __init__(self, *names):
                self.names = names

            def files(self):
                return list(self.names)

            def verify(self, *_, **__):
                looked.append(type(self).__name__)

        class Engine(Files):
            root, build_id, manifest_hash = self.root / "engines" / "kaiju" / "fixed", "fixed", "0" * 64

        class Database(Files):
            pass

        class Reference(Files):
            path, sha256, parts, records, limits = self.root / "manifest.json", "1" * 64, ("p1",), 7, None

        class Adapter:
            engine, _inspected = Engine("engine.json"), {"cli_checked": True}
        controller = SimpleNamespace(adapter_factory=Adapter, store=SimpleNamespace(project_root=self.root))
        profile = KaijuProfile(mode="greedy", threads=16)

        def workers(*, unread=0, budget=65536, chunks=1000):
            looked.clear()
            started.clear()
            with patch.multiple(jobs, KaijuAdapter=Adapter, EnginePin=Engine, DatabasePin=Database, PackedReference=Reference,
                                known_digests=lambda paths: ((("identity", "digest"),), unread)), \
                    patch.object(helpers.sys, "platform", "linux"), patch.dict(os.environ), \
                    patch.object(helpers, "start", side_effect=lambda count, *rest, **named: started.append(
                        (count, *rest, named)) or "helpers"):
                os.environ.pop("METAPOOL_HELPERS", None)
                return jobs.chunk_workers(controller, "owned", self.run, self.work, SimpleNamespace(
                    profile=profile, memory_budget_mb=budget), Database("1.fmi"), Reference("a.r13"), Adapter(),
                    dict(parts={"p1": "1.fmi"}, profile=profile, run=self.run), chunks, self.check)
        self.assertEqual(workers(), "helpers")
        self.assertEqual(sorted(looked), ["Database", "Engine", "Reference"])  # all looked at before any is started
        (count, setup, here, named), = started
        job, = setup.arguments
        self.assertEqual((count, setup.module, setup.function, setup.known),
                         (16, jobs.__name__, "chunk_helper", (("identity", "digest"),)))
        self.assertEqual((job.at_once, job.memory_mb, job.work["kaiju_threads"], job.inspected, job.build_id,
                          job.engine_manifest, job.engines), (16, 4096, 1, {"cli_checked": True}, "fixed", "0" * 64,
                                                              str(self.root / "engines" / "kaiju")))
        self.assertEqual((named["folder"], named["log"], named["check"]),
                         (self.work, self.run / "logs" / "helpers.stderr.log", self.check))
        self.assertIsInstance(here.__self__, jobs.ChunkWork)
        self.assertEqual(here.__self__.kaiju_profile.threads, 16)  # alone, it has all of them
        self.assertEqual(workers(chunks=40), "helpers")
        self.assertEqual((started[0][0], started[0][1].arguments[0].memory_mb,
                          started[0][1].arguments[0].work["kaiju_threads"]), (5, 13107, 3))
        self.assertEqual(workers(budget=512), "helpers")
        self.assertEqual((started[0][0], started[0][1].arguments[0].memory_mb), (5, 102))
        for case in (dict(chunks=15), dict(budget=100), dict(unread=jobs.STORE_MIN_BYTES)):
            with self.subTest(**case):
                self.assertIsInstance(workers(**case), helpers.Here)
                self.assertEqual(started, [])

    def test_a_levels_job_the_disk_cannot_hold_even_in_groups_is_refused_before_it_writes(self):
        # with groups only a disk too small for even the smallest group is refused
        # (here the job's 33 reads, below MIN_GROUP_OBJECTS).
        from metapool.platform.disk import GIB, Room
        from metapool.runtime import greedy_jobs as jobs
        groups = []
        with patch.object(jobs, "planning_room", return_value=Room(1 * GIB, 1 * GIB)):
            with self.assertRaises(JobError) as refused:
                self.levels(self.passes(groups))
        message = str(refused.exception)
        self.assertIn("to search even 33 reads at a time", message)
        self.assertIn("only 1.0 GiB can be written", message)
        self.assertIn("4.0 GiB MetaPool keeps free", message)
        self.assertEqual((self.calls, groups), ([], []))         # nothing prepared, nothing searched
        self.assertFalse((self.work / "greedy-levels-group.json").exists())

    def test_groups_are_sized_by_the_room_and_by_what_a_group_cost(self):
        from metapool.platform.disk import FLOOR, GIB, Room
        from metapool.runtime import greedy_jobs as jobs
        messages = []
        controller = SimpleNamespace(_emit=lambda *a: messages.append(a[-1]), _disk_guard=None)
        objects, canonical = 10_000_000, 5_340_000_000       # ten million pairs of 2x250
        used = []

        class Sampler:                                       # what a group took at its fullest
            def __init__(self, path, held=0, every=0.25):
                pass

            def close(self):
                return used[-1]

        def take(free, first=1):
            with patch.object(jobs, "planning_room", return_value=Room(free, free)), \
                    patch.object(jobs, "_FreeSampler", Sampler):
                return groups.begin(first)

        with patch.object(jobs, "_FreeSampler", Sampler):
            groups = jobs._LevelGroups(controller, "run", self.work, objects, canonical)
        # before any group has run the job is admitted by LEVELS_PRIOR_RATIO bytes per canonical byte ...
        self.assertAlmostEqual(groups.cost(), 534 * jobs.LEVELS_PRIOR_RATIO)
        # ... and its first group sized by LEVELS_FIRST_RATIO (a group too large is cut where it stands)
        expected = 534 * jobs.LEVELS_FIRST_RATIO
        self.assertAlmostEqual(groups.expected(), expected)
        # a group takes the room above the floor, less one chunk (it ends on a whole
        # chunk); the published chunks and results of the end are not subtracted again
        chunk = jobs.CHUNK_OBJECTS
        room = FLOOR + (6_000_000 + chunk) * expected
        self.assertEqual(take(room), 6_000_000)
        self.assertIn("in groups of up to 6000000 reads (about 2 to go)", messages[-1])
        self.assertIn(f"a group needs about {6_000_000 * expected / GIB:.1f} GiB", messages[-1])
        # ... with its last chunk, whole, inside the room
        for extra in (0, 1, 2, 255, 256, 257, 511, 512):
            (self.work / "greedy-levels-group.json").unlink(missing_ok=True)
            free = int(FLOOR + (8_000_000 + extra) * expected)
            planned = take(free)
            padded = -(-planned // chunk) * chunk               # it ends on a whole chunk
            self.assertLessEqual(padded * expected, free - FLOOR, extra)
        (self.work / "greedy-levels-group.json").unlink()
        self.assertEqual(take(room), 6_000_000)
        # a resume of that group is the same group, whatever the room now
        self.assertEqual(take(room * 3 // 4), 6_000_000)
        # a large job, 11,730,185 pairs of 443 bytes, with ~130 GiB of room: one group
        (self.work / "greedy-levels-group.json").unlink()
        self.assertGreater((130 * GIB - FLOOR) / (443 * jobs.LEVELS_FIRST_RATIO), 11_730_185)
        self.assertEqual(take(room), 6_000_000)
        used.append(200_000 * 100_000)                       # it cost 100,000 bytes a read
        with patch.object(jobs, "_FreeSampler", Sampler):
            self.assertEqual(groups.run(lambda: 7, 200_000), 7)
        self.assertFalse((self.work / "greedy-levels-group.json").exists())
        self.assertEqual(json.loads((self.work / "greedy-levels-cost.json").read_text()),
                         {"bytes_per_object": 100_000.0})
        # the next group: the measured cost and its margin, and the whole room
        self.assertAlmostEqual(groups.cost(), 100_000 * jobs.LEVELS_COST_MARGIN)
        room = FLOOR + (500_000 + chunk) * 125_000
        self.assertEqual(take(room, first=200_001), 500_000)
        # a cheaper group never lowers it; after a group the disk guard stopped none is more than
        # half as large, and what a read costs is only what was measured
        used.append(100)
        groups.run(lambda: 0, 500_000)
        self.assertAlmostEqual(groups.measured, 100_000.0)
        self.assertEqual(take(room, first=9_700_001), 300_000)
        controller._disk_guard = SimpleNamespace(low=Room(3 * GIB, 3 * GIB))
        used.append(0)
        with self.assertRaises(ProcessCancelled):
            groups.run(lambda: (_ for _ in ()).throw(ProcessCancelled("guard")), 300_000)
        self.assertEqual((groups.at_most, groups.measured), (150_000, 100_000.0))
        self.assertFalse((self.work / "greedy-levels-group.json").exists())
        self.assertEqual(take(room, first=200_001), 150_000)
        # a fresh controller (a resumed job) reads both back
        again = jobs._LevelGroups(controller, "run", self.work, objects, canonical)
        self.assertEqual((again.at_most, again.cost()), (150_000, 125_000.0))
        # below the smallest group: refused, naming what it needs
        with self.assertRaises(JobError) as refused:
            take(FLOOR, first=9_700_001)
        self.assertIn(f"to search even {jobs.MIN_GROUP_OBJECTS} reads at a time", str(refused.exception))
        with patch.dict(os.environ, {"METAPOOL_GREEDY_LEVELS_GROUP": "many"}):
            with self.assertRaisesRegex(JobError, "must be a number"):
                take(room)

    def test_a_job_whose_results_would_not_fit_is_refused_before_it_searches(self):
        # the end — every chunk published, the results of every read written —
        # is checked on its own, and the last group after all the others are published
        from metapool.platform.disk import FLOOR, Room
        from metapool.runtime import greedy_jobs as jobs
        controller = SimpleNamespace(_emit=lambda *a: None, _disk_guard=None)
        objects = 1_000_000

        class Sampler:
            def __init__(self, path, held=0, every=0.25):
                pass

            def close(self):
                return 0

        end = objects * (jobs.PUBLISHED_PER_OBJECT + jobs.RESULTS_PER_OBJECT)
        with patch.object(jobs, "_FreeSampler", Sampler):
            cheap = jobs._LevelGroups(controller, "run", self.work, objects, 1)    # a read costs ~1 byte
            with patch.object(jobs, "planning_room", return_value=Room(FLOOR + end - 1, FLOOR + end - 1)):
                with self.assertRaises(JobError) as refused:
                    cheap.begin(1)
            self.assertIn(f"to search even {jobs.MIN_GROUP_OBJECTS} reads at a time", str(refused.exception))
            self.assertIn("the room for the results", str(refused.exception))
            self.assertFalse((self.work / "greedy-levels-group.json").exists())
            with patch.object(jobs, "planning_room", return_value=Room(FLOOR + end, FLOOR + end)):
                self.assertEqual(cheap.begin(1), objects)                         # one group
            (self.work / "greedy-levels-group.json").unlink()                     # not a resume of it
            # an expensive read: the last group must still fit beside the chunks published before it
            costly = jobs._LevelGroups(controller, "run2", self.work, objects, objects * 1000)
            cost = costly.cost()
            last = int((objects - jobs.MIN_GROUP_OBJECTS) * jobs.PUBLISHED_PER_OBJECT
                       + (jobs.MIN_GROUP_OBJECTS + jobs.CHUNK_OBJECTS) * cost)
            self.assertGreater(last, end)
            with patch.object(jobs, "planning_room", return_value=Room(FLOOR + last - 1, FLOOR + last - 1)):
                with self.assertRaises(JobError):
                    costly.begin(1)
            with patch.object(jobs, "planning_room", return_value=Room(FLOOR + last + 1, FLOOR + last + 1)):
                self.assertGreaterEqual(costly.begin(1), jobs.MIN_GROUP_OBJECTS)

    def test_the_windows_copy_of_the_results_is_kept_out_of_the_groups(self):
        # the window copies the results to its own folder when the job is done. On the
        # drive of the Linux disk that copy needs the drive's own free space — ext4.vhdx keeps
        # the blocks the groups made it take — so the groups and the end of the job leave it.
        from metapool.platform.disk import FLOOR, Room, gib
        from metapool.runtime import greedy_jobs as jobs
        objects, chunk = 1_000_000, jobs.CHUNK_OBJECTS
        controller = SimpleNamespace(_emit=lambda *a: None, _disk_guard=None,
                                     delivery=Path("/mnt/g/MetaPool/work/wsl-client/runtime"))

        class Sampler:
            def __init__(self, path, held=0, every=0.25):
                pass

            def close(self):
                return 0

        copy = objects * jobs.RESULTS_PER_OBJECT
        end = objects * jobs.PUBLISHED_PER_OBJECT + copy
        linux = 10 ** 15                                   # Linux's own disk is not what limits here
        plan = self.work / "greedy-levels-group.json"
        with patch.object(jobs, "_FreeSampler", Sampler):
            groups = jobs._LevelGroups(controller, "run", self.work, objects, 1)        # a read costs ~1 byte
            drive = FLOOR + end + copy                     # the end of the job and the copy, no more
            with patch.object(jobs, "planning_room", return_value=Room(drive, linux, drive, "G:")):
                self.assertEqual(groups.begin(1), objects)
            plan.unlink()
            with patch.object(jobs, "planning_room", return_value=Room(drive - 1, linux, drive - 1, "G:")):
                with self.assertRaises(JobError) as refused:
                    groups.begin(1)
            # shown as the drive shows it: the room kept for the copy is part of what is needed
            self.assertIn(f"needs about {gib(drive)} GiB", str(refused.exception))
            self.assertIn(f"only {gib(drive - 1)} GiB can be written", str(refused.exception))
            self.assertFalse(plan.exists())
            # a measured read of 10,000 bytes: the group is sized from the room less the copy
            groups.measured = 8000.0
            cost = groups.cost()
            self.assertEqual(cost, 10_000)
            drive = int(FLOOR + (500_000 + chunk) * cost + copy)
            with patch.object(jobs, "planning_room", return_value=Room(drive, linux, drive, "G:")):
                self.assertEqual(groups.begin(1), 500_000)
                plan.unlink()
                # the copy goes to another drive, or no window copies this job: nothing is kept
                for delivery in (Path("/mnt/d/MetaPool/work/wsl-client/runtime"), None):
                    controller.delivery = delivery
                    self.assertEqual(groups.begin(1), int((drive - FLOOR) // cost) - chunk)
                    plan.unlink()
            # the drive of the Linux disk is not known: only Linux's own room is known
            controller.delivery = Path("/mnt/g/MetaPool/work/wsl-client/runtime")
            with patch.object(jobs, "planning_room", return_value=Room(drive, drive)):
                self.assertEqual(groups.begin(1), int((drive - FLOOR) // cost) - chunk)
                plan.unlink()
            # Linux, not the drive, limits even after the copy: the copy takes nothing from Linux
            with patch.object(jobs, "planning_room", return_value=Room(drive - copy, drive - copy, 10 ** 15, "G:")):
                self.assertEqual(groups.begin(1), 500_000)

    def test_the_copy_needs_the_drives_own_space_and_a_resumed_group_the_end(self):
        # the room planned for the groups counts the blocks ext4.vhdx holds, which
        # only Linux writes again; the window's copy needs the drive's own free space, checked as
        # the drive shows it before every group. And a group kept from a stopped attempt is
        # resumed as it was sealed, never resized — but only while the job can still finish.
        from metapool.platform.disk import FLOOR, Room, gib
        from metapool.runtime import greedy_jobs as jobs
        from metapool.runtime.store import atomic_json
        objects = 1_000_000
        controller = SimpleNamespace(_emit=lambda *a: None, _disk_guard=None,
                                     delivery=Path("/mnt/g/MetaPool/work/wsl-client/runtime"))

        class Sampler:
            def __init__(self, path, held=0, every=0.25):
                pass

            def close(self):
                return 0

        copy = objects * jobs.RESULTS_PER_OBJECT
        linux = 10 ** 15
        planned = Room(linux, linux, 10 ** 14, "G:")       # the blocks the disk holds: room enough to plan
        plan = self.work / "greedy-levels-group.json"
        with patch.object(jobs, "_FreeSampler", Sampler):
            groups = jobs._LevelGroups(controller, "run", self.work, objects, 1)   # a read costs ~1 byte
            with patch.object(jobs, "planning_room", return_value=planned):
                with patch.object(jobs, "room", return_value=Room(FLOOR + copy, linux, FLOOR + copy, "G:")):
                    self.assertEqual(groups.begin(1), objects)
                plan.unlink()
                with patch.object(jobs, "room", return_value=Room(FLOOR + copy - 1, linux, FLOOR + copy - 1, "G:")):
                    with self.assertRaises(JobError) as refused:
                        groups.begin(1)
                    self.assertIn(f"need up to {gib(copy)} GiB on drive G:, which has {gib(FLOOR + copy - 1)} GiB "
                                  "free", str(refused.exception))
                    self.assertFalse(plan.exists())
                    # the copy goes to another drive, or no window copies this job: nothing to check here
                    for delivery in (Path("/mnt/d/MetaPool/work/wsl-client/runtime"), None):
                        controller.delivery = delivery
                        self.assertEqual(groups.begin(1), objects)
                        plan.unlink()
            # a resumed group: the end of the job is checked on a resume too
            end = objects * (jobs.PUBLISHED_PER_OBJECT + jobs.RESULTS_PER_OBJECT)
            atomic_json(plan, {"first": 1, "take": 300_000})
            with patch.object(jobs, "planning_room", return_value=Room(FLOOR + end - 1, FLOOR + end - 1)):
                with self.assertRaises(JobError) as refused:
                    groups.begin(1)
            self.assertIn("the room for the results", str(refused.exception))
            self.assertTrue(plan.exists())                 # kept, for a resume with more room
            with patch.object(jobs, "planning_room", return_value=Room(FLOOR + end, FLOOR + end)):
                self.assertEqual(groups.begin(1), 300_000)  # as sealed: fits would make it 1,000,000
            self.assertEqual(jobs.levels_need(objects, objects, 1.0), end)

    def test_a_turn_saved_to_the_drive_of_the_linux_disk_keeps_room_for_both_copies(self):
        # a turn of an analysis in turns names in its manifest the drive its results
        # are saved to; on the drive of the Linux disk that is a second copy, and both are checked
        from metapool.platform.disk import FLOOR, Room
        from metapool.runtime import greedy_jobs as jobs
        objects = 1_000_000
        copy = objects * jobs.RESULTS_PER_OBJECT
        linux = 10 ** 15
        planned = Room(linux, linux, 10 ** 14, "G:")

        class Sampler:
            def __init__(self, path, held=0, every=0.25):
                pass

            def close(self):
                return 0

        plan = self.work / "greedy-levels-group.json"
        cases = (("/mnt/g/MetaPool/work/wsl-client/runtime", "G:", 2), ("/mnt/g/MetaPool/work/wsl-client/runtime", "D:", 1),
                 (None, "G:", 1), (None, None, 0), ("/mnt/d/MetaPool/work/wsl-client/runtime", "D:", 0))
        for delivery, output, copies in cases:
            manifest = {"output_drive": output} if output else {}
            controller = SimpleNamespace(_emit=lambda *a: None, _disk_guard=None,
                                         delivery=Path(delivery) if delivery else None,
                                         store=SimpleNamespace(manifest=lambda run_id, manifest=manifest: manifest))
            with self.subTest(delivery=delivery, output=output), patch.object(jobs, "_FreeSampler", Sampler), \
                    patch.object(jobs, "planning_room", return_value=planned):
                groups = jobs._LevelGroups(controller, "run", self.work, objects, 1)
                self.assertEqual(groups.output_drive, output)
                if copies:
                    with patch.object(jobs, "room", return_value=Room(FLOOR + copies * copy - 1, linux,
                                                                      FLOOR + copies * copy - 1, "G:")):
                        with self.assertRaisesRegex(JobError, "copies of the results"):
                            groups.begin(1)
                    self.assertFalse(plan.exists())
                with patch.object(jobs, "room", return_value=Room(FLOOR + copies * copy, linux,
                                                                  FLOOR + copies * copy, "G:")):
                    self.assertEqual(groups.begin(1), objects)
                plan.unlink()
        # a store that cannot read the manifest: no saved copy is assumed (the plan counted it anyway)
        broken = SimpleNamespace(manifest=MagicMock(side_effect=JobError("gone")))
        controller = SimpleNamespace(_emit=lambda *a: None, _disk_guard=None, delivery=None, store=broken)
        with patch.object(jobs, "_FreeSampler", Sampler):
            self.assertIsNone(jobs._LevelGroups(controller, "run", self.work, objects, 1).output_drive)

    def test_a_low_space_stop_while_a_group_is_prepared_halves_the_next_group(self):
        # a stop before the passes divided what the group had written by
        # one read, so the resume asked for hundreds of TiB; and the check before each chunk
        # refused with a JobError the groups did not recognise, so the same group came back.
        from metapool.platform.disk import FLOOR, GIB, Room
        from metapool.runtime import greedy_jobs as jobs
        from metapool.runtime.jobs import low_space_error
        controller = SimpleNamespace(_emit=lambda *a: None, _disk_guard=None)
        objects, canonical = 10_000_000, 5_340_000_000

        class Sampler:
            def __init__(self, path, held=0, every=0.25):
                pass

            def close(self):
                return 5 * GIB                               # what the preparation had written

        with patch.object(jobs, "_FreeSampler", Sampler):
            groups = jobs._LevelGroups(controller, "run", self.work, objects, canonical)
            chunk = jobs.CHUNK_OBJECTS
            free = int(FLOOR + (6_000_000 + chunk) * groups.expected())
            space = Room(free, free)
            with patch.object(jobs, "planning_room", return_value=space):
                self.assertEqual(groups.begin(1), 6_000_000)
                # a Stop is not about space: the plan and the estimate stay
                groups.abandon(ProcessCancelled("Stop"))
                self.assertIsNone(groups.measured)
                self.assertEqual(groups.begin(1), 6_000_000)
                # the check before a chunk refused: the group halves; the 5 GiB its reads took so far are
                # less than the guess, which stays
                cost = groups.cost()
                groups.abandon(low_space_error(Room(3 * GIB, 3 * GIB)))
                self.assertEqual((groups.at_most, groups.measured, groups.cost()), (3_000_000, None, cost))
                self.assertFalse((self.work / "greedy-levels-group.json").exists())
                self.assertEqual(groups.begin(1), 3_000_000)
                again = jobs._LevelGroups(controller, "run", self.work, objects, canonical)
                self.assertEqual((again.at_most, again.measured), (3_000_000, None))

    def test_a_stop_with_few_reads_left_can_always_be_resumed(self):
        # the disk filled (by something else) while the last 500 reads had 50 GiB: their "cost" became
        # 100 MiB a read, doubled, and a resume asked for 190 GiB for what takes a few MiB. The one read of a last
        # group was counted as a whole chunk besides
        from metapool.platform.disk import FLOOR, GIB, Room
        from metapool.runtime import greedy_jobs as jobs
        from metapool.runtime.jobs import low_space_error
        controller = SimpleNamespace(_emit=lambda *a: None, _disk_guard=None)

        class Sampler:
            def __init__(self, path, held=0, every=0.25):
                pass

            def close(self):
                return 4 * 2 ** 20                           # what the 500 reads had taken
        objects, room = 10_000_000, Room(FLOOR + 50 * GIB, FLOOR + 50 * GIB)
        with patch.object(jobs, "_FreeSampler", Sampler), patch.object(jobs, "planning_room", return_value=room):
            groups = jobs._LevelGroups(controller, "run", self.work, objects, objects * 534)
            self.assertEqual(groups.begin(objects - 499), 500)
            groups.abandon(low_space_error(Room(3 * GIB, 3 * GIB)))
            again = jobs._LevelGroups(controller, "run", self.work, objects, objects * 534)
            self.assertEqual(again.begin(objects - 499), 500)
            # ... in one group, and a resume after a mere Stop keeps the passes it has
            passes = self.work / "greedy-levels"
            passes.mkdir()
            (passes / "1B.requests").write_text("kept")
            again.abandon(ProcessCancelled("Stop"))
            self.assertEqual(jobs._LevelGroups(controller, "run", self.work, objects, objects * 534).begin(objects - 499),
                             500)
            self.assertEqual((passes / "1B.requests").read_text(), "kept")
        self.assertEqual(jobs.levels_need(1, 1, 1000.0), max(1000, jobs.PUBLISHED_PER_OBJECT + jobs.RESULTS_PER_OBJECT))
        self.assertEqual(jobs.levels_need(1, 1, 10_000.0), 10_000)

    def test_passes_of_another_group_go_before_the_room_is_measured(self):
        # passes of a group that cannot come back were counted as room
        # and deleted only after the next group's chunks had been prepared beside them.
        from metapool.platform.disk import Room
        from metapool.runtime import greedy_jobs as jobs
        controller = SimpleNamespace(_emit=lambda *a: None, _disk_guard=None)
        folder = self.work / "greedy-levels"
        held = []

        class Sampler:
            def __init__(self, path, kept=0, every=0.25):
                held.append(kept)

            def close(self):
                return 0

        def passes():
            folder.mkdir(exist_ok=True)
            (folder / "1B.requests").write_bytes(b"x" * 1000)

        with patch.object(jobs, "_FreeSampler", Sampler), \
                patch.object(jobs, "planning_room", return_value=Room(10 ** 15, 10 ** 15)):
            groups = jobs._LevelGroups(controller, "run", self.work, 1_000_000, 534_000_000)
            passes()                                         # left by an attempt with no plan
            groups.begin(1)
            self.assertEqual((folder.exists(), held[-1]), (False, 0))
            passes()                                         # this group's own, stopped in a pass
            groups.begin(1)                                  # its resume: the same group
            self.assertEqual((folder.is_dir(), held[-1]), (True, 1000))
            groups.begin(400_001)                            # the plan names another group
            self.assertEqual((folder.exists(), held[-1]), (False, 0))

    def test_a_stop_after_the_last_publication_leaves_no_passes_behind(self):
        # every chunk published, the passes not yet deleted — a resume
        # finds nothing to search and never reached them again.
        groups = []
        with patch("metapool.runtime.greedy_jobs.CHUNK_OBJECTS", 4), \
                patch.dict(os.environ, {"METAPOOL_GREEDY_LEVELS_GROUP": "10"}):
            self.levels(self.passes(groups))
            folder = self.work / "greedy-levels"
            folder.mkdir()
            (folder / "3B.requests").write_text("left behind")
            (self.work / "greedy-levels-group.json").write_text('{"first": 25, "take": 10}')
            groups.clear()
            before = len(self.calls)
            result = self.levels(self.passes(groups))
        self.assertEqual((groups, len(self.calls), result.classified), ([], before, 33))
        self.assertFalse(folder.exists())
        self.assertFalse((self.work / "greedy-levels-group.json").exists())

    def test_a_resume_at_another_forced_size_is_another_group(self):
        # a plan naming this first read made a resume "the same group" even
        # when a forced size (checks) made it another one: its passes stayed, counted as room,
        # until the new group's chunks had been prepared beside them.
        from metapool.platform.disk import Room
        from metapool.runtime import greedy_jobs as jobs
        controller = SimpleNamespace(_emit=lambda *a: None, _disk_guard=None)
        folder = self.work / "greedy-levels"
        held = []

        class Sampler:
            def __init__(self, path, kept=0, every=0.25):
                held.append(kept)

            def close(self):
                return 0

        with patch.object(jobs, "_FreeSampler", Sampler), \
                patch.object(jobs, "planning_room", return_value=Room(10 ** 15, 10 ** 15)):
            groups = jobs._LevelGroups(controller, "run", self.work, 1_000_000, 534_000_000)
            with patch.dict(os.environ, {"METAPOOL_GREEDY_LEVELS_GROUP": "1000"}):
                self.assertEqual(groups.begin(1), 1000)
                folder.mkdir()                               # its passes, stopped
                (folder / "1B.requests").write_bytes(b"x" * 1000)
                self.assertEqual(groups.begin(1), 1000)      # resumed at the same size: kept
                self.assertEqual((folder.is_dir(), held[-1]), (True, 1000))
            with patch.dict(os.environ, {"METAPOOL_GREEDY_LEVELS_GROUP": "500"}):
                self.assertEqual(groups.begin(1), 500)       # another size: another group
                self.assertEqual((folder.exists(), held[-1]), (False, 0))

    def test_killed_after_a_disk_stop_was_told_the_smaller_group_is_not_forgotten(self):
        # the plan went before the smaller size was written: killed in between, the job planned the
        # group the disk had just stopped once more. Now it is told first, and a plan left larger is not taken
        from metapool.platform.disk import FLOOR, GIB, Room
        from metapool.runtime import greedy_jobs as jobs
        from metapool.runtime.jobs import low_space_error
        controller = SimpleNamespace(_emit=lambda *a: None, _disk_guard=None)
        plan, cost = self.work / "greedy-levels-group.json", self.work / "greedy-levels-cost.json"
        passes = self.work / "greedy-levels"

        class Sampler:
            def __init__(self, path, held=0, every=0.25):
                pass

            def close(self):
                return 5 * GIB

        class Killed(BaseException):
            pass
        unlink = Path.unlink

        def killed(path, *args, **options):
            if path == plan:
                self.assertEqual(json.loads(cost.read_text())["at_most"], 3_000_000)
                raise Killed
            return unlink(path, *args, **options)
        with patch.object(jobs, "_FreeSampler", Sampler):
            groups = jobs._LevelGroups(controller, "run", self.work, 10_000_000, 5_340_000_000)
            free = int(FLOOR + (6_000_000 + jobs.CHUNK_OBJECTS) * groups.expected())
            with patch.object(jobs, "planning_room", return_value=Room(free, free)):
                self.assertEqual(groups.begin(1), 6_000_000)
                passes.mkdir()
                (passes / "1B.requests").write_text("of the larger group")
                with patch.object(Path, "unlink", killed), self.assertRaises(Killed):
                    groups.abandon(low_space_error(Room(3 * GIB, 3 * GIB)))
                self.assertEqual(json.loads(plan.read_text())["take"], 6_000_000)
                again = jobs._LevelGroups(controller, "run", self.work, 10_000_000, 5_340_000_000)
                self.assertEqual(again.begin(1), 3_000_000)
                self.assertFalse(passes.exists())
                # fewer reads left than a group may have: all of them, no more
                self.assertEqual(again.begin(9_950_001), 50_000)

    def test_a_disk_too_full_for_the_estimate_still_plans_the_next_group_anew(self):
        # the estimate was written before the plan was deleted, so a disk
        # too full for that small file kept the plan, and the resume brought the same group back.
        import errno
        from metapool.platform.disk import Room
        from metapool.runtime import greedy_jobs as jobs
        controller = SimpleNamespace(_emit=lambda *a: None, _disk_guard=None)
        write = jobs.atomic_json

        class Sampler:
            def __init__(self, path, kept=0, every=0.25):
                pass

            def close(self):
                return 0

        def atomic_json(path, value):
            if Path(path).name == "greedy-levels-cost.json":
                raise OSError(errno.ENOSPC, "No space left on device")
            write(path, value)

        full = OSError(errno.ENOSPC, "No space left on device")
        with patch.object(jobs, "_FreeSampler", Sampler), patch.object(jobs, "atomic_json", atomic_json), \
                patch.object(jobs, "planning_room", return_value=Room(10 ** 15, 10 ** 15)):
            groups = jobs._LevelGroups(controller, "run", self.work, 1_000_000, 534_000_000)
            taken = groups.begin(1)
            self.assertTrue((self.work / "greedy-levels-group.json").is_file())
            with self.assertRaises(OSError) as stopped:
                groups.run(lambda: (_ for _ in ()).throw(full), taken)
        self.assertIs(stopped.exception, full)               # the job's own error, not the estimate's
        self.assertFalse((self.work / "greedy-levels-group.json").exists())
        self.assertFalse((self.work / "greedy-levels-cost.json").exists())
        self.assertEqual(groups.at_most, taken // 2)         # halved for this attempt at least

    def test_passes_of_a_levels_attempt_go_when_the_job_resumes_another_way(self):
        # the passes and the plan of a levels attempt went only at the end of
        # a levels run; a resume by another method (more memory, or levels off) kept them for good.
        groups = []
        with patch("metapool.runtime.greedy_jobs.CHUNK_OBJECTS", 4), \
                patch.dict(os.environ, {"METAPOOL_GREEDY_LEVELS_GROUP": "10"}):
            self.levels(self.passes(groups))
        folder = self.work / "greedy-levels"
        folder.mkdir()
        (folder / "3B.requests").write_text("left behind")
        (self.work / "greedy-levels-group.json").write_text('{"first": 25, "take": 10}')
        before = len(self.calls)
        with patch("metapool.runtime.greedy_jobs.CHUNK_OBJECTS", 4), \
                patch.dict(os.environ, {"METAPOOL_GREEDY_LEVELS": "0"}):
            result = self.levels(self.passes(groups))
        self.assertEqual((len(self.calls), result.classified), (before, 33))
        self.assertFalse(folder.exists())
        self.assertFalse((self.work / "greedy-levels-group.json").exists())

    def test_poisoned_finished_chunk_never_runs_new_queries(self):
        self.execute()
        folder = self.work / "greedy-chunks" / "000000000001"
        (folder / "unexpected.txt").write_text("tampered")
        self.calls.clear()
        with self.assertRaisesRegex(JobError, "completed chunk changed"):
            self.execute()
        self.assertEqual(self.calls, [])

    def test_manifest_change_refuses_finished_chunk_reuse(self):
        self.execute()
        (self.run / "manifest.json").write_text('{"fixed":false}\n')
        self.calls.clear()
        with self.assertRaisesRegex(JobError, "another configuration"):
            self.execute()
        self.assertEqual(self.calls, [])

    def test_missing_all_part_acknowledgement_cannot_publish_chunk(self):
        original = self.replay
        def incomplete(*args, **kwargs):
            result = original(*args, **kwargs)
            path = Path(kwargs["coverage_output"])
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            rows[0]["parts"] = ["p1"]
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            return result
        self.replay = incomplete
        with self.assertRaisesRegex(JobError, "every selected part"):
            self.execute()
        self.assertFalse((self.work / "greedy-chunks" / "000000000001").exists())


class PreparationStubTests(unittest.TestCase):
    """-P runs on a tiny index built once per engine build, not on a database part."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.builds = 0

        def build_index(*, proteins, prefix, log_prefix):
            self.builds += 1
            self.assertEqual(Path(proteins).read_bytes(), STUB_PROTEIN)
            Path(str(prefix) + ".fmi").write_bytes(b"stub index")
            return Path(str(prefix) + ".fmi")

        engine = SimpleNamespace(build_id="1.10.3-greedy-frontier-v3-linux-ubuntu24-v1", manifest_hash="ab" * 32)
        self.adapter = SimpleNamespace(engine=engine, build_index=build_index)
        self.controller = SimpleNamespace(store=SimpleNamespace(work_root=self.root))
        self.database = SimpleNamespace(taxonomy=self.root / "nodes.dmp")

    def inputs(self):
        return _preparation_inputs(self.controller, self.adapter, {"p1": self.root / "1.fmi"}, self.database)

    def test_stub_is_built_once_and_reused(self):
        index, nodes = self.inputs()
        self.assertEqual((index.read_bytes(), nodes.read_bytes()), (b"stub index", STUB_NODES))
        self.assertEqual(self.inputs(), (index, nodes))
        self.assertEqual(self.builds, 1)

    def test_changed_stub_is_set_aside_and_rebuilt(self):
        index, _ = self.inputs()
        index.write_bytes(b"other bytes!")
        self.assertEqual(self.inputs()[0].read_bytes(), b"stub index")
        self.assertEqual(self.builds, 2)
        self.assertEqual(len(list((self.root / "_greedy-prep-stub").glob("*.set-aside-*"))), 1)

    def test_a_stub_that_another_job_has_mended_meanwhile_stays(self):
        """Two jobs found it damaged; the slower one set the new stub aside, and the other had lost it."""
        index, mended = self.inputs()[0], []
        index.write_bytes(b"other bytes!")

        real, waiting = greedy_jobs.set_aside, [True]

        def slower(folder, seen):
            if waiting:                 # this job found the damage too, and comes to it when another one has mended all
                waiting.clear()
                mended.append(self.inputs()[0].stat().st_ino)
            return real(folder, seen)
        with patch.object(greedy_jobs, "set_aside", slower):
            self.assertEqual(self.inputs()[0], index)
        self.assertEqual(([index.stat().st_ino], self.builds), (mended, 2))
        self.assertEqual(len(list((self.root / "_greedy-prep-stub").glob("*.set-aside-*"))), 1)

    def test_a_stub_cut_short_is_built_again(self):
        index, _ = self.inputs()
        for number, spoil in enumerate((lambda: (index.parent / "stub.json").write_text("", encoding="utf-8"),
                                        lambda: (index.parent / "stub.json").write_text("[]", encoding="utf-8"),
                                        index.unlink, (index.parent / "stub.json").unlink), 2):
            spoil()
            self.assertEqual(self.inputs()[0].read_bytes(), b"stub index")
            self.assertEqual(self.builds, number)

    def test_the_stub_another_job_publishes_in_this_instant_stays(self):
        """Published between two looks at the folder, it was set aside while that job's chunks read it."""
        look, theirs = greedy_jobs.folder_id, []

        def looked(folder):
            answer = look(folder)
            if not theirs:
                theirs.append(None)
                theirs[0] = self.inputs()
            return answer
        with patch.object(greedy_jobs, "folder_id", looked):
            self.assertEqual(self.inputs(), theirs[0])
        self.assertEqual(theirs[0][0].read_bytes(), b"stub index")
        self.assertEqual([path.name for path in (self.root / "_greedy-prep-stub").iterdir()], [theirs[0][0].parent.name])

    def test_without_builder_the_first_part_is_used(self):
        plain = SimpleNamespace(engine=self.adapter.engine)
        self.assertEqual(_preparation_inputs(self.controller, plain, {"p1": self.root / "1.fmi"}, self.database),
                         (self.root / "1.fmi", self.root / "nodes.dmp"))


if __name__ == "__main__":
    unittest.main()
