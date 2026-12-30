"""The next database part read into free memory while a part is searched (runtime/read_ahead.py); an engine
that reads its index in place keeps its own pages, and a finished part's go when the database does not fit."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from metapool.runtime import read_ahead
from metapool.runtime.parallel_parts import sliding_window
from metapool.runtime.read_ahead import (FinishedParts, PartReadAhead, drop_pages, fits_in_memory, free_memory,
                                        read_once, total_memory)

LINE = b"10:00:00 Start classification using 4 threads.\n"  # kaiju.cpp -v; getCurrentTime() is HH:MM:SS
PLENTY = 1 << 50


def wait_until(condition, seconds=60.0):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out")
        time.sleep(0.005)


class FreeMemoryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.meminfo = Path(self.temporary.name) / "meminfo"

    def tearDown(self):
        self.temporary.cleanup()

    def free(self, text):
        self.meminfo.write_text(text)
        with mock.patch.object(read_ahead, "MEMINFO", str(self.meminfo)):
            return free_memory()

    def test_mem_free_in_bytes(self):
        self.assertEqual(self.free("MemTotal:  8000000 kB\nMemFree:    123456 kB\nMemAvailable: 999 kB\n"),
                         123456 * 1024)

    def test_unknown_when_it_cannot_be_read(self):
        self.assertIsNone(self.free("MemTotal:  8000000 kB\n"))  # no MemFree line
        self.assertIsNone(self.free("MemFree:  123456 MB\n"))  # another unit
        self.assertIsNone(self.free("MemFree:  many kB\n"))
        with mock.patch.object(read_ahead, "MEMINFO", str(self.meminfo) + ".missing"):
            self.assertIsNone(free_memory())

    def test_mem_total_in_bytes(self):
        self.meminfo.write_text("MemTotal:  8000000 kB\nMemFree:    123456 kB\n")
        with mock.patch.object(read_ahead, "MEMINFO", str(self.meminfo)):
            self.assertEqual(total_memory(), 8000000 * 1024)
        self.meminfo.write_text("MemFree:    123456 kB\n")
        with mock.patch.object(read_ahead, "MEMINFO", str(self.meminfo)):
            self.assertIsNone(total_memory())


class FitsInMemoryTests(unittest.TestCase):
    """Whether the page cache can hold every part at once (then no finished part is dropped)."""

    def test_the_files_and_the_spare(self):
        with tempfile.TemporaryDirectory() as folder:
            first, second = Path(folder) / "a.fmi", Path(folder) / "b.fmi"
            first.write_bytes(b"x" * 10)
            second.write_bytes(b"y" * 20)
            spare = read_ahead.SPARE_BYTES
            self.assertTrue(fits_in_memory([first, second], total=lambda: 30 + spare))
            self.assertFalse(fits_in_memory([first, second], total=lambda: 29 + spare))
            # unknown: nothing is dropped
            self.assertTrue(fits_in_memory([first, second], total=lambda: None))
            self.assertTrue(fits_in_memory([first, Path(folder) / "missing.fmi"], total=lambda: 1))
            with mock.patch.object(read_ahead, "total_memory", lambda: 1):
                self.assertFalse(fits_in_memory([first]))


class DropPagesTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / "part.fmi"
        self.path.write_bytes(b"index")

    def tearDown(self):
        self.temporary.cleanup()

    def test_dont_need_on_the_whole_file(self):
        calls = []
        with mock.patch.object(read_ahead.os, "posix_fadvise", lambda *args: calls.append(args), create=True), \
                mock.patch.object(read_ahead.os, "POSIX_FADV_DONTNEED", 4, create=True):
            self.assertTrue(drop_pages(self.path))
        self.assertEqual([call[1:] for call in calls], [(0, 0, 4)])

    def test_false_where_it_cannot_be_given(self):
        def refuse(*args):
            raise OSError(22, "refused")
        with mock.patch.object(read_ahead.os, "posix_fadvise", refuse, create=True), \
                mock.patch.object(read_ahead.os, "POSIX_FADV_DONTNEED", 4, create=True):
            self.assertFalse(drop_pages(self.path))
            self.assertFalse(drop_pages(self.path.with_name("missing.fmi")))
        if not hasattr(os, "posix_fadvise"):
            self.assertFalse(drop_pages(self.path))  # Windows


class ReadOnceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / "part.fmi"
        self.path.write_bytes(bytes(range(256)) * 40)  # 10,240 bytes

    def tearDown(self):
        self.temporary.cleanup()

    def test_the_whole_file_when_free_memory_holds_it(self):
        outcome = read_once(self.path, free=lambda: PLENTY)
        self.assertTrue(outcome["read"])
        self.assertEqual((outcome["read_bytes"], outcome["size_bytes"], outcome["free_bytes"]), (10240, 10240, PLENTY))

    def test_nothing_read_without_room(self):
        just_short = 10240 + read_ahead.SPARE_BYTES - 1
        outcome = read_once(self.path, free=lambda: just_short)
        self.assertEqual((outcome["read"], outcome["reason"]), (False, "free memory too small"))
        self.assertNotIn("read_bytes", outcome)
        self.assertTrue(read_once(self.path, free=lambda: just_short + 1)["read"])

    def test_nothing_read_when_free_memory_is_unknown(self):
        outcome = read_once(self.path, free=lambda: None)
        self.assertEqual((outcome["read"], outcome["reason"]), (False, "free memory unknown"))
        with mock.patch.object(read_ahead, "MEMINFO", str(self.path) + ".missing"):
            self.assertEqual(read_once(self.path)["reason"], "free memory unknown")  # the default: MemFree

    def test_stop_is_asked_before_each_block(self):
        asked = []

        def stop():
            asked.append(1)
            return len(asked) > 3
        with mock.patch.object(read_ahead, "BLOCK_BYTES", 1024):
            outcome = read_once(self.path, stop=stop, free=lambda: PLENTY)
        self.assertEqual((outcome["read"], outcome["reason"], outcome["read_bytes"]), (False, "stopped", 3 * 1024))

    def test_the_read_stops_once_the_free_memory_falls_below_the_spare(self):
        # asked at the start, then every RECHECK_BLOCKS blocks: another program may take memory meanwhile
        answers = iter([PLENTY, PLENTY, read_ahead.SPARE_BYTES - 1])
        with mock.patch.object(read_ahead, "BLOCK_BYTES", 1024), mock.patch.object(read_ahead, "RECHECK_BLOCKS", 2):
            outcome = read_once(self.path, free=lambda: next(answers))
            whole = read_once(self.path, free=lambda: PLENTY)
        self.assertEqual((outcome["read"], outcome["reason"], outcome["read_bytes"], outcome["free_bytes_at_stop"]),
                         (False, "free memory fell below the spare", 4 * 1024, read_ahead.SPARE_BYTES - 1))
        self.assertEqual((whole["read"], whole["read_bytes"]), (True, 10240))

    def test_a_missing_file_or_no_regular_file(self):
        self.assertEqual(read_once(self.path.with_name("missing.fmi"), free=lambda: PLENTY)["read"], False)
        folder = read_once(Path(self.temporary.name), free=lambda: PLENTY)
        self.assertFalse(folder["read"])
        self.assertNotIn("read_bytes", folder)


class PartReadAheadTests(unittest.TestCase):
    """start(), the engine's log line, the drop of the part's own pages and the read of the next part."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.indexes = []
        for number in (1, 2, 3):
            index = root / f"part{number:04d}.fmi"
            index.write_bytes(b"index %d" % number)
            self.indexes.append(index)
        self.logs = root / "logs"
        self.logs.mkdir()
        self.record = self.logs / "mem2-read-ahead.jsonl"
        self.dropped, self.read = [], []
        self.patch = mock.patch.object(read_ahead, "POLL_SECONDS", 0.005)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.temporary.cleanup()

    def log(self, number):
        return self.logs / f"mem2-pass1-{number:06d}.stderr.log"

    def ahead(self, read=None):
        def reading(path, *, stop, free):
            self.read.append(Path(path).name)
            return {"read": True, "read_bytes": 7}
        return PartReadAhead(self.indexes, self.log, self.record, "pass1",
                             drop=lambda path: self.dropped.append(Path(path).name) or True,
                             read=read or reading, free=lambda: PLENTY)

    def lines(self):
        if not self.record.exists():
            return []
        return [json.loads(line) for line in self.record.read_text(encoding="utf-8").splitlines()]

    def test_once_the_index_is_loaded_its_pages_go_and_the_next_part_is_read(self):
        with self.ahead() as ahead:
            ahead.start(1)
            time.sleep(0.05)
            self.assertEqual((self.dropped, self.read), ([], []))  # Kaiju has not said it yet
            self.log(1).write_bytes(b"Parameters:\n  run mode: MEM\n" + LINE)
            wait_until(lambda: self.lines())
            ahead.finished(1)
        self.assertEqual((self.dropped, self.read), (["part0001.fmi"], ["part0002.fmi"]))
        [line] = self.lines()
        self.assertEqual((line["stage"], line["part"], line["next"], line["own_pages_dropped"], line["read"]),
                         ("pass1", 1, 2, True, True))

    def test_an_earlier_attempts_log_does_not_count(self):
        self.log(1).write_bytes(LINE)  # left by a stopped attempt
        with self.ahead() as ahead:
            ahead.start(1)
            self.assertFalse(self.log(1).exists())
            time.sleep(0.05)
            self.assertEqual((self.dropped, self.read), ([], []))
            ahead.finished(1)
        self.assertEqual(self.lines()[0]["skipped"], "its search ended before the line came")

    def test_the_last_part_keeps_its_pages(self):
        self.log(3).write_bytes(LINE)
        with self.ahead() as ahead:
            ahead.start(3)
            time.sleep(0.05)
            ahead.finished(3)
        self.assertEqual((self.dropped, self.read, self.lines()), ([], [], []))
        self.assertTrue(self.log(3).exists())  # nothing watches it

    def test_a_next_part_that_has_started_is_not_read(self):
        with self.ahead() as ahead:
            ahead.start(1)
            ahead.start(2)  # two at once: part 2's engine reads it
            self.log(1).write_bytes(LINE)
            wait_until(lambda: any(line["part"] == 1 for line in self.lines()))
            ahead.finished(1)
            ahead.finished(2)
        part1 = [line for line in self.lines() if line["part"] == 1][0]
        self.assertEqual((part1["own_pages_dropped"], part1["skipped"]), (True, "the next part had started"))
        self.assertEqual(self.read, [])

    def test_the_read_stops_when_the_next_part_starts_or_the_pass_ends(self):
        for finish in ("start", "close"):
            with self.subTest(finish=finish):
                self.read.clear()
                self.record.unlink(missing_ok=True)
                reading = threading.Event()

                def read(path, *, stop, free):
                    reading.set()
                    wait_until(stop)
                    return {"read": False, "reason": "stopped"}
                ahead = self.ahead(read)
                ahead.start(1)
                self.log(1).write_bytes(LINE)
                self.assertTrue(reading.wait(60))
                if finish == "start":
                    ahead.start(2)
                    # the read stopped before the pass closed: start(2) alone stopped it
                    wait_until(lambda: [line for line in self.lines() if line["part"] == 1])
                ahead.close()
                [line] = [line for line in self.lines() if line["part"] == 1]
                self.assertEqual(line["reason"], "stopped")

    def test_a_search_that_ends_first_and_a_closed_pass(self):
        with self.ahead() as ahead:
            ahead.start(1)
            ahead.finished(1)
            wait_until(lambda: self.lines())
            ahead.start(2)
        self.assertEqual([line["skipped"] for line in self.lines()],
                         ["its search ended before the line came", "the pass ended"])
        ahead.start(1)  # after close(): nothing starts
        self.log(1).write_bytes(LINE)
        time.sleep(0.05)
        self.assertEqual((self.dropped, self.read), ([], []))

    def test_searching_says_when_a_search_ended_even_when_it_failed(self):
        with self.ahead() as ahead:
            ahead.start(1)

            def search(number, threads):
                raise RuntimeError("engine failed")
            with self.assertRaisesRegex(RuntimeError, "engine failed"):
                ahead.searching(search)(1, 4)
            wait_until(lambda: self.lines())
        self.assertEqual(self.lines()[0]["skipped"], "its search ended before the line came")

    def test_only_kaijus_own_line_counts(self):
        # the lines before it name files: a path holding the words is no sign that the index is loaded
        misleading = (b"  input file 1: /data/ Start classification using 4 threads.\n"
                      b"  output file: /x/Start classification using 4 threads.\n"
                      b"10:00:00 Reading database\n Reading taxonomic tree from file /n/ 10:00:00 Start classification"
                      b" using 4 threads.\n")
        with self.ahead() as ahead:
            ahead.start(1)
            self.log(1).write_bytes(misleading)
            time.sleep(0.05)
            self.assertEqual((self.dropped, self.read), ([], []))
            self.log(1).write_bytes(misleading + b"10:00:01 Start classification using 4 threads")  # not ended yet
            time.sleep(0.05)
            self.assertEqual((self.dropped, self.read), ([], []))
            self.log(1).write_bytes(misleading + LINE)
            wait_until(lambda: self.lines())
            ahead.finished(1)
        self.assertEqual((self.dropped, self.read), (["part0001.fmi"], ["part0002.fmi"]))

    def test_a_line_seen_as_the_search_ended_does_nothing(self):
        # the line read just as the search (or the pass) ended; nothing dropped, nothing read
        self.log(1).write_bytes(LINE)
        ended = threading.Event()
        ended.set()
        self.assertFalse(PartReadAhead._loaded(self.log(1), ended))
        with mock.patch.object(PartReadAhead, "_loaded", lambda self, log, ended: ended.set() or True):
            with self.ahead() as ahead:
                ahead.start(1)
                wait_until(lambda: self.lines())
                ahead.finished(1)
        self.assertEqual((self.dropped, self.read), ([], []))
        self.assertEqual(self.lines()[0]["skipped"], "its search ended before the line came")

    def test_a_stalled_record_write_holds_up_nothing_else(self):
        # the record has its own lock; start(), finished() and close() never wait for its file
        ahead = self.ahead()
        ahead._note_lock.acquire()  # a write that does not return
        try:
            ahead.start(1)
            self.log(1).write_bytes(LINE)
            wait_until(lambda: self.read)  # the thread has read and now waits to note it
            began = time.monotonic()
            ahead.start(2)
            ahead.finished(1)
            with mock.patch.object(read_ahead, "JOIN_SECONDS", 0.2):
                ahead.close()
            self.assertLess(time.monotonic() - began, 8.0)
        finally:
            ahead._note_lock.release()
        wait_until(lambda: self.lines())

    def in_place(self, release):
        def reading(path, *, stop, free):
            self.read.append(Path(path).name)
            return {"read": True, "read_bytes": 7}
        return PartReadAhead(self.indexes, self.log, self.record, "pass1", in_place=True, release=release,
                             drop=lambda path: self.dropped.append(Path(path).name) or True,
                             read=reading, free=lambda: PLENTY)

    def test_in_place_the_parts_own_pages_stay(self):
        # the engine maps its index: those pages are its index, never dropped while it searches
        with self.in_place(False) as ahead:
            ahead.start(1)
            self.log(1).write_bytes(LINE)
            wait_until(lambda: self.lines())
            ahead.finished(1)
        self.assertEqual((self.dropped, self.read), ([], ["part0002.fmi"]))
        [line] = self.lines()
        self.assertEqual((line["part"], line["next"], line["in_place"], line["read"]), (1, 2, True, True))
        self.assertNotIn("own_pages_dropped", line)

    def test_in_place_a_finished_part_goes_when_the_database_does_not_fit(self):
        with self.in_place(True) as ahead:
            for number in (1, 2, 3):
                ahead.start(number)
                self.log(number).write_bytes(LINE)
                if number < 3:
                    wait_until(lambda: any(line.get("next") == number + 1 for line in self.lines()))
                self.assertEqual(len(self.dropped), number - 1)  # not while it searches
                ahead.finished(number)
                self.assertEqual(len(self.dropped), number)  # at once, before the next part starts
        self.assertEqual(self.dropped, ["part0001.fmi", "part0002.fmi", "part0003.fmi"])  # the last one too
        self.assertEqual(sorted((line["stage"], line["part"]) for line in self.lines() if line.get("released") is True),
                         [("pass1", 1), ("pass1", 2), ("pass1", 3)])

    def test_release_follows_the_fit_unless_given(self):
        with mock.patch.object(read_ahead, "total_memory", lambda: 1):
            self.assertTrue(PartReadAhead(self.indexes, self.log, self.record, "pass1", in_place=True).release)
            self.assertFalse(PartReadAhead(self.indexes, self.log, self.record, "pass1").release)  # a copy: never
            self.assertFalse(PartReadAhead(self.indexes, self.log, self.record, "pass1", in_place=True,
                                           release=False).release)
        with mock.patch.object(read_ahead, "total_memory", lambda: PLENTY):
            self.assertFalse(PartReadAhead(self.indexes, self.log, self.record, "pass1", in_place=True).release)

    def test_a_stalled_record_write_holds_up_no_release(self):
        ahead = self.in_place(True)
        ahead._note_lock.acquire()  # a write that does not return
        try:
            began = time.monotonic()
            ahead.finished(1)
            self.assertEqual(self.dropped, ["part0001.fmi"])  # dropped at once; its record waits
            with mock.patch.object(read_ahead, "JOIN_SECONDS", 0.2):
                ahead.close()
            self.assertLess(time.monotonic() - began, 8.0)
        finally:
            ahead._note_lock.release()
        wait_until(lambda: self.lines())
        self.assertEqual(self.lines()[0]["released"], True)

    def test_a_failed_release_is_noted_and_never_raised(self):
        def drop(path):
            raise OSError("no such device")
        with PartReadAhead(self.indexes, self.log, self.record, "pass1", in_place=True, release=True, drop=drop,
                           read=lambda path, *, stop, free: {"read": False}, free=lambda: PLENTY) as ahead:
            ahead.finished(2)
        [line] = self.lines()
        self.assertEqual(line["part"], 2)
        self.assertIn("no such device", line["error"])

    def test_a_release_drops_again_while_the_pages_stay(self):
        # an engine's mapping can outlive it a moment (drop_released); the release waits for the pages to go
        shares = iter([1.0, 0.0])
        with PartReadAhead(self.indexes, self.log, self.record, "pass1", in_place=True, release=True,
                           drop=lambda path: self.dropped.append(Path(path).name) or True,
                           read=lambda path, *, stop, free: {"read": False}, free=lambda: PLENTY,
                           resident=lambda path: next(shares)) as ahead:
            ahead.finished(2)
            self.assertEqual(self.dropped, ["part0002.fmi", "part0002.fmi"])  # before the next part starts
        [line] = self.lines()
        self.assertEqual((line["part"], line["released"], line["tries"], line["left"]), (2, True, 2, 0.0))

    def test_no_thread_to_be_had(self):
        with mock.patch.object(read_ahead.threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
            with self.ahead() as ahead:
                ahead.start(1)  # does not raise: the part loads as before
                ahead.finished(1)
        self.assertEqual((self.dropped, self.read, self.lines()), ([], [], []))

    def test_two_parts_at_once_in_the_sliding_window(self):
        # the window's own threads and order: every part but the last noted once, merges in order, no thread left
        merged = []

        def search(number, threads):
            self.log(number).write_bytes(LINE)
            if number < 3:
                wait_until(lambda: any(line["part"] == number for line in self.lines()))
        with self.ahead() as ahead:
            sliding_window([1, 2, 3], 2, 2, search=ahead.searching(search), merge=merged.append,
                           before_start=ahead.start)
        self.assertEqual(merged, [1, 2, 3])
        by_part = {line["part"]: line for line in self.lines()}
        self.assertEqual(sorted(by_part), [1, 2])
        for line in by_part.values():
            self.assertTrue(line.get("read") is True or line.get("skipped") == "the next part had started", line)
        self.assertNotIn("part0001.fmi", self.read)
        self.assertFalse([thread for thread in threading.enumerate() if thread.name.startswith("metapool-read-ahead")])

    def test_an_error_is_noted_and_never_raised(self):
        def read(path, *, stop, free):
            raise MemoryError("no buffer")
        with self.ahead(read) as ahead:
            ahead.start(1)
            self.log(1).write_bytes(LINE)
            wait_until(lambda: self.lines())
            ahead.finished(1)
        self.assertIn("MemoryError", self.lines()[0]["error"])

    def test_the_real_read_of_a_next_part(self):
        # the default read_once on a real file, with MemFree as the free memory
        with mock.patch.object(read_ahead, "free_memory", lambda: PLENTY):
            ahead = PartReadAhead(self.indexes, self.log, self.record, "pass1", drop=lambda path: True)
            ahead.start(2)
            self.log(2).write_bytes(LINE)
            wait_until(lambda: self.lines())
            ahead.finished(2)
            ahead.close()
        [line] = self.lines()
        self.assertEqual((line["part"], line["read"], line["read_bytes"], line["size_bytes"]), (2, True, 7, 7))


class FinishedPartsTests(unittest.TestCase):
    """Greedy by levels: a finished part's pages dropped, but for the parts that start the next pass."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.indexes = {}
        for number in (1, 2, 3, 4):
            index = root / f"part{number:04d}.fmi"
            index.write_bytes(b"index %d" % number)
            self.indexes[f"part{number:04d}"] = index
        self.record = root / "logs" / "greedy-levels-released.jsonl"
        self.record.parent.mkdir()
        self.dropped = []

    def tearDown(self):
        self.temporary.cleanup()

    def parts(self, **options):
        return FinishedParts(self.indexes, self.record, drop=lambda path: self.dropped.append(Path(path).stem) or True,
                             **options)

    def lines(self):
        if not self.record.exists():
            return []
        return [json.loads(line) for line in self.record.read_text(encoding="utf-8").splitlines()]

    def test_the_last_parts_of_a_pass_stay_for_the_next(self):
        parts, order, parallel = self.parts(in_place=True, release=True), list(self.indexes), 2
        for name, level_order in (("A", order), ("1B", order[::-1])):  # every other pass backward (pass_order)
            keep = set(level_order[-parallel:])
            for part in level_order:
                parts.finished(part, name, part in keep)
        self.assertEqual(parts.held, {"part0001", "part0002"})
        parts.end()
        self.assertEqual(parts.held, set())
        self.assertEqual([(line["pass"], line["part"], line["released"]) for line in self.lines()],
                         [("A", "part0001", True), ("A", "part0002", True),  # 3 and 4 start pass 1B
                          ("1B", "part0004", True), ("1B", "part0003", True),
                          ("end", "part0001", True), ("end", "part0002", True)])
        self.assertEqual(self.dropped, ["part0001", "part0002", "part0004", "part0003", "part0001", "part0002"])

    def test_the_parts_the_next_group_starts_with_stay_at_its_end(self):
        # a group whose last pass ran backward holds the parts the next group's pass A starts with
        from metapool.runtime.greedy_jobs import pass_order
        order, parallel = list(self.indexes), 2
        for passes, held, at_end in ((("A", "1B"), {"part0001", "part0002"}, []),
                                     (("A",), {"part0003", "part0004"}, ["part0003", "part0004"])):
            with self.subTest(passes=passes):
                self.dropped.clear()
                self.record.unlink(missing_ok=True)
                parts = self.parts(in_place=True, release=True)
                for number, name in enumerate(passes):
                    level_order = pass_order(order, number)
                    keep = set(level_order[-parallel:])  # as greedy_jobs._run_levels
                    for part in level_order:
                        parts.finished(part, name, part in keep)
                self.assertEqual(parts.held, held)
                before = len(self.dropped)
                parts.end(keep=set(pass_order(order, 0)[:parallel]))  # as greedy_jobs._run_levels
                self.assertEqual(parts.held, set())
                self.assertEqual(self.dropped[before:], at_end)
                self.assertEqual([line["part"] for line in self.lines() if line["pass"] == "end"], at_end)

    def test_a_note_never_raises(self):
        # neither a line that cannot be made nor a file that cannot be written
        unwritable = Path(self.temporary.name) / "missing" / "record.jsonl"
        for record in (self.record, unwritable):
            read_ahead.note(record, {"part": object()})
            read_ahead.note(unwritable, {"part": 1})
            PartReadAhead(list(self.indexes.values()), lambda number: self.record, record, "pass1")._note(
                {"part": object()})
        self.assertEqual((self.lines(), unwritable.exists()), ([], False))

    def test_nothing_dropped_for_a_copy_or_a_database_that_fits(self):
        for options in ({"in_place": False, "release": True}, {"in_place": True, "release": False}):
            parts = self.parts(**options)
            self.assertFalse(parts.enabled)
            parts.finished("part0001", "A", False)
            parts.end()
        self.assertEqual((self.dropped, self.lines()), ([], []))
        with mock.patch.object(read_ahead, "total_memory", lambda: PLENTY):
            self.assertFalse(self.parts(in_place=True).enabled)
        with mock.patch.object(read_ahead, "total_memory", lambda: 1):
            self.assertTrue(self.parts(in_place=True).enabled)

    def test_a_failed_drop_is_noted_and_never_raised(self):
        def drop(path):
            raise OSError("no such device")
        FinishedParts(self.indexes, self.record, in_place=True, release=True, drop=drop).finished("part0002", "A", False)
        [line] = self.lines()
        self.assertEqual((line["pass"], line["part"]), ("A", "part0002"))
        self.assertIn("no such device", line["error"])

    def test_a_finished_part_is_dropped_again_while_its_pages_stay(self):
        # a short session's mapping outlives it a moment (drop_released); finished() and end() wait for it
        shares = iter([1.0, 0.5, 0.0, 0.0])
        parts = FinishedParts(self.indexes, self.record, in_place=True, release=True,
                              drop=lambda path: self.dropped.append(Path(path).stem) or True,
                              resident=lambda path: next(shares))
        parts.finished("part0002", "T", False)
        parts.finished("part0003", "T", True)
        parts.end()
        self.assertEqual(self.dropped, ["part0002", "part0002", "part0002", "part0003"])
        self.assertEqual([(line["pass"], line["part"], line["tries"], line["left"]) for line in self.lines()],
                         [("T", "part0002", 3, 0.0), ("end", "part0003", 1, 0.0)])
        self.assertGreaterEqual(self.lines()[0]["waited_seconds"], 0.01)  # 5 ms, then 10 ms


class DropReleasedTests(unittest.TestCase):
    """A part's pages dropped, and dropped again while they stay (an engine's mapping outliving it)."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / "part.fmi"
        self.path.write_bytes(b"index")
        self.drops = 0

    def tearDown(self):
        self.temporary.cleanup()

    def drop(self, path):
        self.assertEqual(Path(path), self.path)
        self.drops += 1
        return True

    def test_dropped_again_until_the_pages_go(self):
        shares = iter([1.0, 1.0, 0.004])
        began = time.monotonic()
        outcome = read_ahead.drop_released(self.path, self.drop, lambda path: next(shares))
        self.assertEqual((outcome["released"], outcome["tries"], outcome["left"], self.drops), (True, 3, 0.004, 3))
        self.assertGreaterEqual(time.monotonic() - began, 0.0149)  # 5 ms, then 10 ms, but for a clock's rounding
        self.assertGreaterEqual(outcome["waited_seconds"], 0.0149)

    def test_a_drop_that_takes_at_once_is_given_once(self):
        outcome = read_ahead.drop_released(self.path, self.drop, lambda path: 0.0)
        self.assertEqual((outcome["tries"], outcome["left"], self.drops), (1, 0.0, 1))

    def test_given_up_after_the_settle_time(self):
        with mock.patch.object(read_ahead, "SETTLE_SECONDS", 0.05):
            began = time.monotonic()
            outcome = read_ahead.drop_released(self.path, self.drop, lambda path: 1.0)
        self.assertEqual((outcome["released"], outcome["left"]), (True, 1.0))
        self.assertEqual(outcome["tries"], self.drops)
        self.assertGreater(self.drops, 2)
        self.assertGreaterEqual(outcome["waited_seconds"], 0.05)
        self.assertLess(time.monotonic() - began, 2.5)

    def test_the_steps_double_up_to_their_cap(self):
        sleeps, this_thread, real_sleep = [], threading.get_ident(), time.sleep

        def sleep(seconds):  # time.sleep is the module's: another thread's sleeps still sleep
            if threading.get_ident() == this_thread:
                sleeps.append(seconds)
            else:
                real_sleep(seconds)
        with mock.patch.object(read_ahead, "SETTLE_SECONDS", 1e9), \
                mock.patch.object(read_ahead.time, "sleep", sleep):
            shares = iter([1.0] * 9 + [0.0])
            read_ahead.drop_released(self.path, self.drop, lambda path: next(shares))
        self.assertEqual(sleeps, [0.005, 0.01, 0.02, 0.04, 0.08, 0.16, 0.25, 0.25, 0.25])

    def test_a_hint_that_cannot_be_given_is_not_measured(self):
        def resident(path):
            raise AssertionError("not asked")
        self.assertEqual(read_ahead.drop_released(self.path, lambda path: False, resident), {"released": False})

    def test_a_share_that_cannot_be_told(self):
        self.assertEqual(read_ahead.drop_released(self.path, self.drop, lambda path: None), {"released": True})
        shares = iter([1.0, None])
        outcome = read_ahead.drop_released(self.path, self.drop, lambda path: next(shares))
        self.assertEqual((outcome["tries"], outcome["left"], self.drops), (2, None, 3))

    def test_a_given_drop_without_resident_is_given_once(self):
        # a test's drop drops nothing: the real share of the file would never fall
        self.assertEqual(read_ahead.drop_released(self.path, self.drop), {"released": True})
        self.assertEqual(self.drops, 1)

    def test_the_defaults_are_drop_pages_and_resident_share(self):
        shares = iter([0.5, 0.0])
        with mock.patch.object(read_ahead, "drop_pages", self.drop), \
                mock.patch.object(read_ahead, "resident_share", lambda path: next(shares)):
            outcome = read_ahead.drop_released(self.path)
        self.assertEqual((outcome["tries"], outcome["left"], self.drops), (2, 0.0, 2))


class ResidentShareTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def test_the_sample_windows(self):
        windows = read_ahead.sample_windows
        self.assertEqual((windows(0), windows(1), windows(4096)), ([], [(0, 1)], [(0, 4096)]))
        for pages in (4097, 10_000, 10 ** 7):
            with self.subTest(pages=pages):
                found = windows(pages)
                self.assertEqual(len(found), 64)
                self.assertEqual((found[0], found[-1]), ((0, 64), (pages - 64, 64)))  # the first and last pages
                starts = [first for first, count in found]
                self.assertEqual(starts, sorted(set(starts)))
                self.assertTrue(all(count == 64 and first + count <= pages for first, count in found))

    def test_none_where_it_cannot_be_told(self):
        empty = self.root / "empty.fmi"
        empty.write_bytes(b"")
        for path in (empty, self.root, self.root / "missing.fmi"):
            self.assertIsNone(read_ahead.resident_share(path))
        part = self.root / "part.fmi"
        part.write_bytes(b"index" * 1000)
        with mock.patch.object(read_ahead.sys, "platform", "win32"):
            self.assertIsNone(read_ahead.resident_share(part))

    def test_a_share_of_a_real_file(self):
        part = self.root / "part.fmi"
        part.write_bytes(bytes(range(256)) * 64 * 100)  # 1.6 MB
        share = read_ahead.resident_share(part)
        if sys.platform.startswith("linux"):
            self.assertIsInstance(share, float)
            self.assertTrue(0.0 <= share <= 1.0)
        else:
            self.assertIsNone(share)


if __name__ == "__main__":
    unittest.main()
