"""Several MEM parts searched at once, merged strictly in part order."""
import random
import threading
import time
import unittest

from metapool.platform.process import ProcessRunner
from metapool.runtime.parallel_parts import compact, parts_at_once, reserve_mb, sliding_window, thread_shares

GIB = 1024
PART = 5.4 * GIB  # one nr_euk 2023 part (4.7 GB index) as part_memory_mb estimates it


class CountTests(unittest.TestCase):
    def test_parts_at_once_follows_the_limit_reserve_and_threads(self):
        self.assertEqual(reserve_mb(64 * GIB), 8 * GIB)
        self.assertEqual(reserve_mb(256 * GIB), 25.6 * GIB)
        self.assertEqual(parts_at_once(64 * GIB, PART, 15, 47), 10)
        self.assertEqual(parts_at_once(128 * GIB, PART, 15, 47), 15)   # capped by threads
        self.assertEqual(parts_at_once(128 * GIB, PART, 32, 47), 21)
        self.assertEqual(parts_at_once(512 * GIB, PART, 64, 47), 47)   # never more than the parts
        # One part fits but not with the reserve: one at a time.
        self.assertEqual(parts_at_once(8 * GIB, PART, 15, 47), 1)
        self.assertEqual(parts_at_once(32 * GIB, PART, 1, 47), 1)

    def test_threads_are_shared_out_exactly(self):
        self.assertEqual(thread_shares(15, 10), [2, 2, 2, 2, 2, 1, 1, 1, 1, 1])
        self.assertEqual(sum(thread_shares(15, 10)), 15)
        self.assertEqual(thread_shares(16, 1), [16])
        self.assertEqual(thread_shares(4, 9), [1, 1, 1, 1])  # never a slot without a thread

    def test_compact_lists_ranges(self):
        self.assertEqual(compact([11, 12, 13, 15, 17, 18]), "11–13, 15, 17–18")
        self.assertEqual(compact([3]), "3")


class WindowTests(unittest.TestCase):
    def run_window(self, numbers, parallel, threads=8, fail=None, delays=None):
        merged, lock = [], threading.Lock()
        state = {"running": 0, "peak": 0, "ahead": 0, "threads": set()}

        def search(number, count):
            with lock:
                state["running"] += 1
                state["peak"] = max(state["peak"], state["running"])
                state["threads"].add(count)
            try:
                time.sleep((delays or {}).get(number, random.uniform(0, 0.02)))
                if number == fail:
                    raise RuntimeError(f"part {number} failed")
            finally:
                with lock:
                    state["running"] -= 1

        def merge(number):
            merged.append(number)

        stopped = []
        sliding_window(numbers, parallel, threads, search=search, merge=merge, stop_running=lambda: stopped.append(1))
        return merged, state, stopped

    def test_merges_follow_part_order_whatever_finishes_first(self):
        numbers = list(range(1, 31))
        # Early parts slow, later ones fast: they finish out of order.
        delays = {number: 0.08 if number % 5 == 1 else 0.001 for number in numbers}
        merged, state, _ = self.run_window(numbers, 6, threads=15, delays=delays)
        self.assertEqual(merged, numbers)
        self.assertLessEqual(state["peak"], 6)
        self.assertGreater(state["peak"], 1)
        self.assertEqual(state["threads"], {2, 3})  # 15 threads over 6 slots

    def test_one_at_a_time_is_the_old_order(self):
        merged, state, _ = self.run_window([4, 5, 6], 1)
        self.assertEqual((merged, state["peak"]), ([4, 5, 6], 1))

    def test_a_failed_part_stops_the_others_and_nothing_after_it_is_merged(self):
        with self.assertRaisesRegex(RuntimeError, "part 7 failed"):
            self.run_window(list(range(1, 21)), 4, fail=7)

    def test_failure_calls_stop_running(self):
        stopped = []

        def search(number, count):
            if number == 2:
                raise ValueError("bad part")
            time.sleep(0.05)

        merged = []
        with self.assertRaises(ValueError):
            sliding_window([1, 2, 3, 4], 3, 6, search=search, merge=merged.append,
                           stop_running=lambda: stopped.append(True))
        self.assertTrue(stopped)  # once, or again while a sibling still ran
        self.assertNotIn(2, merged)
        self.assertTrue(all(number < 2 for number in merged))

    def test_stop_running_is_repeated_while_a_sibling_runs(self):
        """An engine that started as the first stop went out is stopped by
        the next one; the window waits for every sibling and raises the first error."""
        stops = []
        release = threading.Event()

        def stop_running():
            stops.append(time.monotonic())
            if len(stops) >= 2:
                release.set()

        def search(number, count):
            if number == 1:
                time.sleep(0.05)  # part 2 runs by now
                raise ValueError("part 1 failed")
            release.wait(120)  # not stopped by the first stop

        started = time.monotonic()
        with self.assertRaisesRegex(ValueError, "part 1 failed"):
            sliding_window([1, 2], 2, 2, search=search, merge=lambda number: None, stop_running=stop_running)
        self.assertGreaterEqual(len(stops), 2)
        self.assertLess(time.monotonic() - started, 60)

    def test_order_dependent_merge_gives_the_same_result_in_parallel(self):
        # A merge whose result depends on order (like a running state): equal for any N.
        def result(parallel):
            state = []
            outputs = {}

            def search(number, count):
                time.sleep(random.uniform(0, 0.01))
                outputs[number] = f"p{number}"

            sliding_window(list(range(1, 25)), parallel, 12, search=search,
                           merge=lambda number: state.append(outputs.pop(number)))
            return state
        self.assertEqual(result(1), result(5))
        self.assertEqual(result(1), result(12))

    def test_runs_ahead_of_the_merge_are_bounded(self):
        seen, lock = {"max": 0}, threading.Lock()
        merged = []
        started = []

        def search(number, count):
            with lock:
                started.append(number)
                seen["max"] = max(seen["max"], number - (len(merged) + 1))
            time.sleep(0.2 if number == 1 else 0.001)  # part 1 holds the merge back

        sliding_window(list(range(1, 41)), 3, 3, search=search, merge=merged.append)
        self.assertEqual(merged, list(range(1, 41)))
        self.assertLess(seen["max"], 2 * 3)


class MemorySumTests(unittest.TestCase):
    def test_the_limit_counts_all_running_engines_together(self):
        runner = ProcessRunner(memory_limit_mb=10_000)
        first, second = object(), object()
        runner._live[first] = 0.0
        runner._live[second] = 0.0
        self.assertEqual(runner._memory_total(first, 6000.0), (6000.0, 2))
        self.assertEqual(runner._memory_total(second, 5000.0), (11000.0, 2))  # over 10 000 together
        runner._live.pop(first)
        self.assertEqual(runner._memory_total(second, 5000.0), (5000.0, 1))

    def test_run_statistics_are_kept_per_thread(self):
        runner = ProcessRunner()
        runner.last_peak_rss_mb = 1.0
        other = []
        thread = threading.Thread(target=lambda: other.append(runner.last_peak_rss_mb))
        thread.start()
        thread.join()
        self.assertEqual((runner.last_peak_rss_mb, other), (1.0, [None]))


if __name__ == "__main__":
    unittest.main()
