"""Greedy by levels: a pass resumed inside itself (runtime/greedy_jobs.LevelPass).

The parts' folds here are numbers per request line and `combine` keeps the larger, as mpgreedy's
fold does (max / or). Every stop is followed by a resume with a new LevelPass, as after closing the
window; the final fold must be byte for byte the fold of a pass that was never stopped, and no part
merged before the stop may be searched again."""
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from metapool.runtime import greedy_jobs
from metapool.runtime.greedy_jobs import LevelPass

PARTS = ["part0001", "part0002", "part0003", "part0004"]
LINES = 50


class Stop(Exception):
    pass


def value(part: str, line: int) -> int:
    return (int(part[-1]) * 37 + line * 11) % 13


class World:
    """A pass folder with its requests, fake parts and a record of what was searched."""

    def __init__(self, root: Path, listing=False, name="1B"):
        self.root, self.listing, self.name = root, listing, name
        root.mkdir(parents=True, exist_ok=True)
        self.requests = root / (f"{name}.requests" if not listing else "P1.requests")
        self.requests.write_text("".join(f"{line:012d}\tB\tWORD{line}\n" for line in range(LINES)), encoding="ascii",
                                 newline="\n")
        self.searched, self.messages, self.counts = [], [], []
        self.stop_at = None  # ("searched" | "merged", part)
        self.shares = []  # (part, threads) as search_part got them
        self.ahead = []  # (part, the part to read ahead) as search_part got them
        self.order = PARTS  # the pass's order of the parts
        self.parallel = 1
        self.combine_dies = False

    def search_part(self, part, requests, out, threads, prefetch=None):
        self.searched.append(part)
        self.shares.append((part, threads))
        self.ahead.append((part, prefetch))
        rows = requests.read_text(encoding="ascii").splitlines()
        text = "".join(f"{part}:{line}\n" if self.listing else f"{value(part, line)}\n" for line in range(len(rows)))
        out.write_text(text, encoding="ascii", newline="\n")

    def combine(self, requests, first, second, out):
        a = first.read_text(encoding="ascii").splitlines()
        b = second.read_text(encoding="ascii").splitlines()
        if self.combine_dies:
            out.write_text("torn\n", encoding="ascii", newline="\n")
            raise Stop("combine killed")
        out.write_text("".join(f"{max(int(x), int(y))}\n" for x, y in zip(a, b)), encoding="ascii", newline="\n")

    def window(self, numbers, search, merge):
        for number in numbers:
            part = self.order[number - 1]
            search(number, 10 - number)  # a share of its own for each part
            if self.stop_at == ("searched", part):
                raise Stop(part)
            merge(number)
            if self.stop_at == ("merged", part):
                raise Stop(part)

    def run(self):
        LevelPass(self.root, self.name, self.requests, self.order, listing=self.listing, search_part=self.search_part,
                  combine=self.combine, emit=self.emit, parallel=self.parallel).run(self.window)

    def emit(self, message, done):
        self.messages.append(message)
        self.counts.append(done)

    def result(self) -> dict:
        if self.listing:
            return {part: Path(f"{self.requests}.{part}").read_bytes() for part in PARTS}
        return {"fold": (self.root / f"{self.name}.fold").read_bytes()}

    def leftovers(self) -> list[str]:
        keep = {self.requests.name, f"{self.name}.done.json", f"{self.name}.fold"} | {
            f"{self.requests.name}.{part}" for part in PARTS}
        return sorted(p.name for p in self.root.iterdir() if p.name not in keep)


class LevelPassTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        whole = World(self.base / "whole")
        whole.run()
        self.whole = whole.result()
        listing = World(self.base / "whole-listing", listing=True)
        listing.run()
        self.whole_listing = listing.result()

    def test_an_uninterrupted_pass_folds_every_part(self):
        expected = "".join(f"{max(value(part, line) for part in PARTS)}\n" for line in range(LINES)).encode()
        self.assertEqual(self.whole["fold"], expected)
        world = World(self.base / "again")
        world.run()
        self.assertEqual(world.searched, PARTS)
        self.assertEqual(world.leftovers(), [])
        self.assertIn("Greedy levels: pass 1B, part0004 done (4 of 4)", world.messages)

    def test_plan_ranges_cover_the_chunks_in_order(self):
        """The planners' ranges of chunks: contiguous, in order, all of them, near-equal sizes."""
        self.assertEqual(greedy_jobs.plan_ranges(0, 15), [(0, 0)])
        self.assertEqual(greedy_jobs.plan_ranges(5, 1), [(0, 5)])
        self.assertEqual(greedy_jobs.plan_ranges(3, 15), [(0, 1), (1, 2), (2, 3)])
        self.assertEqual(greedy_jobs.plan_ranges(10, 4), [(0, 3), (3, 6), (6, 8), (8, 10)])
        for count in range(1, 60):
            for planners in range(1, 20):
                ranges = greedy_jobs.plan_ranges(count, planners)
                self.assertEqual(len(ranges), min(count, planners))
                self.assertEqual([ranges[0][0], ranges[-1][1]], [0, count])
                self.assertTrue(all(a[1] == b[0] for a, b in zip(ranges, ranges[1:])))
                self.assertLessEqual(max(b - a for a, b in ranges) - min(b - a for a, b in ranges), 1)

    def test_a_replay_session_is_sized_by_its_level_files(self):
        """One replay session holds the taxonomy, every floor and one chunk's rows of the level files."""
        nodes = 232581542  # the medium fixture's nodes.dmp
        # measured there: 472-485 MiB a session, 8,151 pairs in 34 chunks, 4.4 MB of level files a chunk
        self.assertGreater(greedy_jobs.replay_session_mb(nodes, 8151, 1 / 34, 34 * 4_400_000), 1.4 * 485)
        base = greedy_jobs.replay_session_mb(nodes, 0, 1 / 34, 0)
        self.assertAlmostEqual(greedy_jobs.replay_session_mb(nodes, 10 ** 6, 1 / 34, 0) - base, 10 ** 6 * 128 / 1048576)
        # the largest chunk's share of the files: a chunk twice as large holds twice as much
        one = greedy_jobs.replay_session_mb(nodes, 0, 1 / 34, 10 ** 9) - base
        self.assertAlmostEqual(greedy_jobs.replay_session_mb(nodes, 0, 2 / 34, 10 ** 9) - base, 2 * one)
        self.assertAlmostEqual(greedy_jobs.chunk_state_mb(1 / 34, 10 ** 9), one + 64)  # the planners' share
        inputs = []
        for number, size in enumerate((100, 300, 100)):  # one long read alone in the middle chunk
            inputs.append(self.base / f"input-{number}")
            inputs[-1].write_bytes(b"x" * size)
        self.assertEqual(greedy_jobs.largest_share(inputs), 0.6)
        self.assertEqual(greedy_jobs.largest_share([]), 0)
        folder = self.base / "oracle"
        folder.mkdir()
        for name, size in (("A.requests", 10), ("A.fold", 5), ("P1.requests", 7), ("P1.requests.p1", 3),
                           ("P1.requests.p2", 4), ("thresholds.tsv", 100)):
            (folder / name).write_bytes(b"x" * size)
        # mpgreedy splits REQUESTS:FOLD at its last colon (Linux paths); relative here, so that a
        # Windows drive letter does not put one in the fold's path
        here = os.getcwd()
        os.chdir(folder)
        self.addCleanup(os.chdir, here)
        oracle = ["--level", "A.requests:A.fold", "--listing", "P1.requests", "--thresholds", "thresholds.tsv",
                  "--defer-listing", "0"]
        self.assertEqual(greedy_jobs.oracle_bytes(oracle, ["p1", "p2"]), 10 + 5 + 7 + 3 + 4)

    def test_the_parts_counter_follows_the_pass(self):
        """The parts this pass has merged (every Greedy message said 0 before)."""
        world = World(self.base / "counter")
        world.run()
        self.assertEqual(world.counts, [0, 1, 2, 3, 4])
        world.counts = []
        world.run()  # sealed
        self.assertEqual(world.counts, [4])
        stopped = World(self.base / "counter-stopped")
        stopped.stop_at = ("merged", PARTS[1])
        with self.assertRaises(Stop):
            stopped.run()
        stopped.stop_at, stopped.counts = None, []
        stopped.run()
        self.assertEqual(stopped.counts, [2, 3, 4])

    def test_watch_shows_the_share_of_requests_answered(self):
        """A pass of hours shows that it moves: the merged parts and the lines of the other folds."""
        world = World(self.base / "watch")
        shown = []
        level_pass = LevelPass(world.root, "1B", world.requests, PARTS, listing=False, search_part=None,
                               combine=None, emit=lambda message, done: shown.append((message, done)), parallel=2)

        def look():
            level_pass._next_report = 0
            level_pass.watch()
            return shown[-1]
        level_pass.watch()  # the pass has not started
        level_pass._merged = {"part0001": None}
        level_pass.output("part0002").write_text("1\n" * 20 + "1", encoding="ascii", newline="\n")
        level_pass._next_report = time.monotonic() + 3600
        level_pass.watch()  # not due yet
        self.assertEqual(shown, [])
        self.assertEqual(look(), ("Greedy levels: pass 1B, 35% of its requests answered (1 of 4 parts done)", 1))
        with open(level_pass.output("part0002"), "a", encoding="ascii", newline="\n") as fold:
            fold.write("\n" + "0\n" * 9)  # read on from where it stopped: 30 lines
        level_pass.output("part0003").write_text("1\n" * 10, encoding="ascii", newline="\n")
        self.assertEqual(look(), ("Greedy levels: pass 1B, 45% of its requests answered (1 of 4 parts done)", 1))
        level_pass.output("part0003").write_text("1\n" * 2, encoding="ascii", newline="\n")  # afresh: 41%
        self.assertEqual(look(), ("Greedy levels: pass 1B, 45% of its requests answered (1 of 4 parts done)", 1))
        level_pass.output("part0002").unlink()  # merged: a whole part
        level_pass._merged["part0002"] = None
        self.assertEqual(look(), ("Greedy levels: pass 1B, 51% of its requests answered (2 of 4 parts done)", 2))
        level_pass._merged.update({"part0003": None, "part0004": None})
        self.assertEqual(look(), ("Greedy levels: pass 1B, 99% of its requests answered (4 of 4 parts done)", 4))

    def test_a_resumed_listing_pass_counts_no_old_output(self):
        """A stopped listing pass leaves the outputs of parts it did not finish;
        they go before the window starts again, so that watch() does not count them as answered."""
        world = World(self.base / "listing-stale", listing=True)
        world.stop_at = ("merged", PARTS[1])
        with self.assertRaises(Stop):
            world.run()
        level_pass = LevelPass(world.root, world.name, world.requests, PARTS, listing=True,
                               search_part=world.search_part, combine=world.combine, emit=world.emit, parallel=1)
        for part in PARTS[2:]:
            level_pass.output(part).write_text("torn\n", encoding="ascii", newline="\n")
        seen = []

        def window(numbers, search, merge):
            seen.append([level_pass.output(part).exists() for part in PARTS])
            world.window(numbers, search, merge)
        world.stop_at, world.searched = None, []
        level_pass.run(window)
        self.assertEqual(seen, [[True, True, False, False]])
        self.assertEqual(world.searched, PARTS[2:])

    def test_each_part_gets_its_thread_share(self):
        """The share sliding_window gives a part reaches its pipeline (a frontier v4 build)."""
        for listing in (False, True):
            with self.subTest(listing=listing):
                world = World(self.base / f"shares-{listing}", listing=listing)
                world.run()
                self.assertEqual(world.shares, [(part, 9 - index) for index, part in enumerate(PARTS)])

    def test_every_other_pass_takes_the_parts_backward(self):
        """Pass 0 (A) forward, pass 1 (1B) backward, and so on: each pass starts with the part the
        pass before ended with."""
        self.assertEqual(greedy_jobs.pass_order(PARTS, 0), PARTS)
        self.assertEqual(greedy_jobs.pass_order(PARTS, 1), PARTS[::-1])
        self.assertEqual(greedy_jobs.pass_order(PARTS, 6), PARTS)
        self.assertEqual(greedy_jobs.pass_order(PARTS, 7), PARTS[::-1])
        self.assertEqual(greedy_jobs.pass_order(["p1"], 1), ["p1"])
        for number in range(8):
            ending = greedy_jobs.pass_order(PARTS, number)[-1]
            self.assertEqual(greedy_jobs.pass_order(PARTS, number + 1)[0], ending)
        backward = World(self.base / "backward")
        backward.order = PARTS[::-1]
        backward.run()
        self.assertEqual(backward.searched, PARTS[::-1])
        self.assertEqual(backward.result(), self.whole)  # max / or: the same fold in any order
        listing = World(self.base / "backward-listing", listing=True)
        listing.order = PARTS[::-1]
        listing.run()
        self.assertEqual(listing.result(), self.whole_listing)

    def test_a_backward_pass_resumes_backward_and_another_order_starts_afresh(self):
        """The record of a stopped pass holds its parts in the order merged; the same order keeps
        them, another one (a pass of an older job, every pass forward) searches every part again."""
        world = World(self.base / "backward-stopped")
        world.order = PARTS[::-1]
        world.stop_at = ("merged", PARTS[2])  # part0004 and part0003 merged
        with self.assertRaises(Stop):
            world.run()
        world.stop_at, world.searched = None, []
        world.run()
        self.assertEqual(world.searched, ["part0002", "part0001"])
        self.assertEqual(world.result(), self.whole)
        other = World(self.base / "forward-after-backward")
        other.order = PARTS[::-1]
        other.stop_at = ("merged", PARTS[2])
        with self.assertRaises(Stop):
            other.run()
        other.order, other.stop_at, other.searched = PARTS, None, []
        other.run()
        self.assertEqual(other.searched, PARTS)
        self.assertEqual(other.result(), self.whole)

    def test_each_part_reads_ahead_the_part_that_takes_its_place(self):
        """The part sliding_window starts when a part's slot frees, `parallel` places on in the
        pass's order (None for the last ones); a resumed pass counts from the parts left."""
        for parallel, order, expected in (
                (1, PARTS, ["part0002", "part0003", "part0004", None]),
                (2, PARTS, ["part0003", "part0004", None, None]),
                (4, PARTS, [None, None, None, None]),
                (1, PARTS[::-1], ["part0003", "part0002", "part0001", None])):
            for listing in (False, True):
                with self.subTest(parallel=parallel, order=order[0], listing=listing):
                    world = World(self.base / f"ahead-{parallel}-{order[0]}-{listing}", listing=listing)
                    world.order, world.parallel = order, parallel
                    world.run()
                    self.assertEqual(world.ahead, list(zip(order, expected)))
        world = World(self.base / "ahead-resumed")
        world.stop_at = ("merged", PARTS[1])
        with self.assertRaises(Stop):
            world.run()
        world.stop_at, world.ahead = None, []
        world.run()
        self.assertEqual(world.ahead, [("part0003", "part0004"), ("part0004", None)])

    def test_parts_named_like_the_pass_files_fold_in_either_order(self):
        """A part may be named «partial» or «combined-2»; its fold is not the pass's
        fold so far nor the file a merge writes, in either order."""
        parts = ["combined-2", "partial", "part0003"]
        expected = "".join(f"{max(k * 7 % 5 + line % 3 for k in range(3))}\n" for line in range(LINES))
        for order in (parts, parts[::-1]):
            with self.subTest(order=order):
                root = self.base / f"names-{order[0]}"
                world = World(root)

                def search_part(part, requests, out, threads, prefetch=None):
                    k = parts.index(part)
                    out.write_text("".join(f"{k * 7 % 5 + line % 3}\n" for line in range(LINES)), encoding="ascii",
                                   newline="\n")

                def window(numbers, search, merge):
                    for number in numbers:
                        search(number, 1)
                        merge(number)
                LevelPass(root, "1B", world.requests, order, listing=False, search_part=search_part,
                          combine=world.combine, emit=world.emit, parallel=1).run(window)
                self.assertEqual((root / "1B.fold").read_text(encoding="ascii"), expected)
                self.assertEqual(world.leftovers(), [])

    def test_a_stop_after_merged_parts_keeps_them(self):
        for kept in range(1, len(PARTS)):
            with self.subTest(kept=kept):
                world = World(self.base / f"merged-{kept}")
                world.stop_at = ("merged", PARTS[kept - 1])
                with self.assertRaises(Stop):
                    world.run()
                world.stop_at, world.searched = None, []
                world.run()
                self.assertEqual(world.searched, PARTS[kept:])  # nothing merged before the stop again
                self.assertEqual(world.result(), self.whole)
                self.assertEqual(world.leftovers(), [])
                self.assertIn(f"Greedy levels: pass 1B, {kept} of 4 parts kept from the stopped run, 1 parts at once",
                              world.messages)

    def test_a_part_searched_but_not_merged_is_searched_again(self):
        world = World(self.base / "searched")
        world.stop_at = ("searched", "part0003")
        with self.assertRaises(Stop):
            world.run()
        world.stop_at, world.searched = None, []
        world.run()
        self.assertEqual(world.searched, ["part0003", "part0004"])
        self.assertEqual(world.result(), self.whole)

    def test_a_killed_combine_leaves_the_fold_kept_before_it(self):
        world = World(self.base / "combine")
        world.stop_at = None
        world.combine_dies = True
        with self.assertRaises(Stop):  # dies merging part0002: the fold of part0001 is kept
            world.run()
        self.assertTrue((world.root / "1B.fold.combined-2").is_file())
        world.combine_dies, world.searched = False, []
        world.run()
        self.assertEqual(world.searched, PARTS[1:])
        self.assertEqual(world.result(), self.whole)
        self.assertEqual(world.leftovers(), [])

    def test_a_stop_before_the_progress_record_starts_the_pass_again(self):
        world = World(self.base / "record")
        real = greedy_jobs.atomic_json
        writes = []

        def second_record_dies(path, data):
            if path.name == "1B.progress.json":
                writes.append(path)
                if len(writes) == 2:  # the fold already holds two parts, the record still says one
                    raise Stop("power cut")
            real(path, data)
        with patch.object(greedy_jobs, "atomic_json", side_effect=second_record_dies), self.assertRaises(Stop):
            world.run()
        world.searched = []
        world.run()
        self.assertEqual(world.searched, PARTS)  # the fold does not match its record: afresh
        self.assertEqual(world.result(), self.whole)

    def test_a_stop_between_the_final_fold_and_the_seal_searches_nothing(self):
        world = World(self.base / "seal")
        real = greedy_jobs.atomic_json

        def seal_dies(path, data):
            if path.name == "1B.done.json":
                raise Stop("power cut")
            real(path, data)
        with patch.object(greedy_jobs, "atomic_json", side_effect=seal_dies), self.assertRaises(Stop):
            world.run()
        self.assertTrue((world.root / "1B.fold").is_file())
        world.searched = []
        world.run()
        self.assertEqual(world.searched, [])
        self.assertEqual(world.result(), self.whole)
        self.assertEqual(world.leftovers(), [])

    def test_a_changed_fold_or_other_requests_start_the_pass_afresh(self):
        world = World(self.base / "tampered")
        world.stop_at = ("merged", "part0002")
        with self.assertRaises(Stop):
            world.run()
        partial = world.root / "1B.fold.partial"
        partial.write_bytes(partial.read_bytes().replace(b"\n", b"\n", 1) + b"9\n")
        world.stop_at, world.searched = None, []
        world.run()
        self.assertEqual(world.searched, PARTS)
        self.assertEqual(world.result(), self.whole)
        other = World(self.base / "requests")
        other.stop_at = ("merged", "part0002")
        with self.assertRaises(Stop):
            other.run()
        other.requests.write_text(other.requests.read_text(encoding="ascii") + "000000000099\tB\tOTHER\n",
                                  encoding="ascii")
        other.stop_at, other.searched = None, []
        other.run()
        self.assertEqual(other.searched, PARTS)
        self.assertEqual(len(other.result()["fold"].splitlines()), LINES + 1)

    def test_a_progress_record_is_trusted_only_whole(self):
        # the fold's SHA-256 does not say which parts the fold holds
        for case in ("one part more", "no digest", "not the first parts"):
            with self.subTest(case=case):
                world = World(self.base / ("record-" + case.replace(" ", "-")))
                world.stop_at = ("merged", "part0001")
                with self.assertRaises(Stop):
                    world.run()
                path = world.root / "1B.progress.json"
                record = json.loads(path.read_text(encoding="utf-8"))
                if case == "one part more":  # its digest no longer matches
                    record["parts"] = ["part0001", "part0002"]
                elif case == "no digest":  # as an older version wrote the record
                    del record["record_sha256"]
                else:  # a right digest, but a part that is not the first one
                    record["parts"] = ["part0002"]
                    record["record_sha256"] = greedy_jobs.record_digest(record)
                path.write_text(json.dumps(record), encoding="utf-8")
                world.stop_at, world.searched = None, []
                world.run()
                self.assertEqual(world.searched, PARTS)  # afresh: no part skipped
                self.assertEqual(world.result(), self.whole)
        listing = World(self.base / "record-listing", listing=True)
        listing.stop_at = ("merged", "part0002")
        with self.assertRaises(Stop):
            listing.run()
        path = listing.root / f"{listing.name}.progress.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        record["outputs"]["part0003"] = record["outputs"]["part0002"]
        path.write_text(json.dumps(record), encoding="utf-8")
        listing.stop_at, listing.searched = None, []
        listing.run()
        self.assertEqual(listing.searched, PARTS)
        self.assertEqual(listing.result(), self.whole_listing)

    def test_a_sealed_pass_is_not_run_again(self):
        world = World(self.base / "sealed")
        world.run()
        world.searched = []
        world.run()
        self.assertEqual(world.searched, [])
        self.assertEqual(world.messages[-1], "Greedy levels: pass 1B kept from the stopped run")
        self.assertEqual(world.result(), self.whole)

    def test_a_listing_pass_keeps_the_outputs_of_finished_parts(self):
        world = World(self.base / "listing", listing=True)
        world.stop_at = ("merged", "part0002")
        with self.assertRaises(Stop):
            world.run()
        world.stop_at, world.searched = None, []
        world.run()
        self.assertEqual(world.searched, ["part0003", "part0004"])
        self.assertEqual(world.result(), self.whole_listing)
        self.assertEqual(world.leftovers(), [])
        changed = World(self.base / "listing-changed", listing=True)
        changed.stop_at = ("merged", "part0003")
        with self.assertRaises(Stop):
            changed.run()
        first = Path(f"{changed.requests}.part0001")
        first.write_text(first.read_text(encoding="ascii") + "extra\n", encoding="ascii")
        changed.stop_at, changed.searched = None, []
        changed.run()
        self.assertEqual(changed.searched, ["part0001", "part0004"])  # only the changed one again
        self.assertEqual(changed.result(), self.whole_listing)


if __name__ == "__main__":
    unittest.main()
