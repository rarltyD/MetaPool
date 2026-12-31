"""What the RAM limit counts (platform/process._private_mb), the memory estimates, and the ending of the engines."""
import os
from pathlib import Path
import signal
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)
from metapool.platform import process
from metapool.platform.process import ProcessRunner, _private_mb
from metapool.results.greedy_replay import (all_parts_memory_mb, coordinator_memory_mb, minimum_memory_mb,
                                            part_memory_mb, session_memory_mb)

STATUS = """Name:\tld-linux-x86-64
VmPeak:\t  900000 kB
VmRSS:\t  443392 kB
RssAnon:\t  367718 kB
RssFile:\t   75674 kB
RssShmem:\t    1024 kB
Threads:\t4
"""


class PrivateMemoryTests(unittest.TestCase):
    def test_mapped_file_pages_are_not_counted(self):
        # a real mpgreedy: VmRSS 433 MiB, of which 74 MiB pages of the protein files
        self.assertAlmostEqual(_private_mb(STATUS), (367718 + 1024) / 1024)

    def test_old_kernels_fall_back_to_vmrss(self):
        self.assertAlmostEqual(_private_mb("Name:\tkaiju\nVmRSS:\t 2048 kB\n"), 2.0)
        self.assertIsNone(_private_mb("Name:\tkaiju\n"))


@unittest.skipUnless(sys.platform == "linux", "the limit is Linux's")
class OpenFilesTests(unittest.TestCase):
    def run_with(self, soft: int, code: str) -> str:
        """`code` in a process that begins with a limit of `soft` files."""
        import resource
        hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
        done = subprocess.run([sys.executable, "-c", "import resource\nfrom metapool.platform.process import *\n" + code],
                              capture_output=True, text=True, timeout=60,
                              env=dict(os.environ, PYTHONPATH=str(Path(process.__file__).resolve().parents[2])),
                              preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard)))
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def test_the_usual_limit_is_raised_and_a_higher_one_stays(self):
        said = "more_open_files()\nprint(resource.getrlimit(resource.RLIMIT_NOFILE)[0])"
        self.assertEqual(self.run_with(256, said), str(process.OPEN_FILES))
        self.assertEqual(self.run_with(10000, said), "10000")

    def test_an_engine_is_waited_for_above_the_thousandth_file(self):
        """select() takes no descriptor above 1,023; a job on a database of 256 parts holds more files than that."""
        done = self.run_with(4096, "import os, sys\nheld = [os.open('/dev/null', os.O_RDONLY) for _ in range(1500)]\n"
                                   "ProcessRunner().run([sys.executable, '-c', 'import time; time.sleep(0.3)'], cwd='.',\n"
                                   "                    stdout='/dev/null', stderr='/dev/null')\nprint('ended')")
        self.assertEqual(done, "ended")


class EstimateTests(unittest.TestCase):
    NODES = 232581542  # the medium fixture's nodes.dmp

    def test_measured_medium_database_fits_the_estimates(self):
        # measured (3 parts of ~50 MB): private memory peaks against the estimates
        index = 50268050
        self.assertGreaterEqual(part_memory_mb(index, self.NODES), 180.8)        # Kaiju on one part
        self.assertGreaterEqual(minimum_memory_mb(index, self.NODES), 180.8 + 157.9)  # + mpmem beside it
        self.assertGreaterEqual(coordinator_memory_mb(self.NODES), 359.1)        # mpgreedy coordinator
        self.assertGreaterEqual(all_parts_memory_mb([index] * 3, self.NODES), 538.3)  # Greedy session job

    def test_all_parts_is_the_sessions_plus_one_coordinator(self):
        sizes = [154147963] * 3
        self.assertAlmostEqual(all_parts_memory_mb(sizes, self.NODES),
                               3 * session_memory_mb(154147963) + coordinator_memory_mb(self.NODES))

    def test_the_coordinator_is_small_beside_a_large_part(self):
        # nr_euk 2026: ~93 GB per part; the merge adds well under 1 %
        part = part_memory_mb(93 * 10 ** 9, self.NODES)
        self.assertLess(minimum_memory_mb(93 * 10 ** 9, self.NODES) - part, 0.01 * part)


class _Process:
    """An engine process as the runner keeps it: its group id and whether its group is measured."""
    def __init__(self, pid, group=True):
        self.pid, self.metapool_group_memory = pid, group


class SharedSampleTests(unittest.TestCase):
    """The groups of every open session and running engine are measured in one pass over
    /proc a sampling interval. Each session measured every session's group in its own pass
    before, so K replay sessions made K x K passes a tenth of a second."""

    def setUp(self):
        self.passes = []
        patches = [mock.patch.object(process.sys, "platform", "linux"),
                   mock.patch.object(process, "groups_resident_mb", self.scan),
                   mock.patch.object(process, "resident_mb", lambda found: 1.5)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def scan(self, pids):
        self.passes.append(set(pids))
        return {pid: 10.0 for pid in pids if pid != 999}   # 999: a group none of whose processes was read

    def expire(self, runner):
        when, measured, totals = runner._group_sample
        runner._group_sample = (when - 2 * process.SESSION_SAMPLE_SECONDS, measured, totals)

    def test_sessions_share_one_pass(self):
        runner = ProcessRunner()
        runner._sessions.update(_Process(100 + number) for number in range(8))
        for _ in range(8):  # each of the eight sessions samples within one interval
            self.assertEqual(runner._sessions_rss_mb(), 80.0)
        self.assertEqual(self.passes, [set(range(100, 108))])
        self.expire(runner)
        self.assertEqual(runner._sessions_rss_mb(), 80.0)
        self.assertEqual(len(self.passes), 2)  # a new interval, a new pass

    def test_a_running_engine_joins_the_pass(self):
        runner = ProcessRunner()
        runner._sessions.update([_Process(100), _Process(101, group=False)])
        runner._live[_Process(200)] = 0.0
        self.assertEqual(runner._groups_mb([200]), {200: 10.0})
        self.assertEqual(self.passes, [{100, 200}])  # the session's group was measured with it
        self.assertEqual(runner._sessions_rss_mb(), 11.5)  # 10 MiB of its group + 1.5 MiB of the other
        self.assertEqual(len(self.passes), 1)
        runner._live[_Process(201)] = 0.0  # a group the last pass did not measure: a pass at once
        self.assertEqual(runner._groups_mb([201]), {201: 10.0})
        self.assertEqual(self.passes[1], {100, 200, 201})

    def test_a_pass_refreshes_every_running_engine(self):
        """The sum takes each engine's figure from the newest pass, not the
        caller's alone beside the others' older ones."""
        runner = ProcessRunner()
        first, second, plain = _Process(200), _Process(201), _Process(202, group=False)
        runner._live.update({first: 1.0, second: 2.0, plain: 3.0})
        self.assertEqual(runner._groups_mb([200]), {200: 10.0})
        self.assertEqual(runner._live, {first: 10.0, second: 10.0, plain: 3.0})
        for total in (5.0, 9.0, 7.0):
            runner._note_total(total)
        self.assertEqual(runner.peak_total_mb, 9.0)

    def test_unread_groups_and_other_systems(self):
        runner = ProcessRunner()
        runner._sessions.add(_Process(999))
        self.assertIsNone(runner._sessions_rss_mb())  # as group_resident_mb's None before
        self.assertEqual(runner._groups_mb([]), {})
        with mock.patch.object(process.sys, "platform", "win32"):
            self.assertEqual(runner._groups_mb([100]), {})
            self.assertEqual(runner._sessions_rss_mb(), 1.5)
        self.assertEqual(len(self.passes), 1)


class StopRunningTests(unittest.TestCase):
    def test_sessions_are_stopped_with_the_running_engines(self):
        """The replays run in several sessions at once; one that fails
        stops the others, as parallel parts stop their siblings, without cancelling the job."""
        runner = ProcessRunner()
        engine, session = _Process(200), _Process(100)
        runner._live[engine] = 0.0
        runner._sessions.add(session)
        stopped = []
        with mock.patch.object(runner, "_stop", stopped.append):
            runner.stop_running()
        self.assertEqual(set(stopped), {engine, session})
        self.assertFalse(runner.cancel_event.is_set())


class LettingGoTests(unittest.TestCase):
    """An engine told to end is there until Linux has taken its memory back: seconds, for a mapped index of 100 GB."""

    def stop(self, *, group_seconds: float, whole_seconds: float) -> tuple:
        """«Stop» at 0:00; the group looks ended after `group_seconds`, its first process can be reaped after `whole_seconds`."""
        clock, sent = [0.0], []

        def sleep(seconds):
            clock[0] += seconds

        class Group:
            pid, starttime, stopped = 4321, 1, False

            def verify_owner(self):
                pass

            def members(self):
                return [{"pid": 4321, "state": "R" if clock[0] < group_seconds else "Z"}]

        class Engine:
            pid, returncode = 4321, None

            def wait(self, timeout=None):
                if timeout is not None and clock[0] + timeout < whole_seconds:
                    raise subprocess.TimeoutExpired("kaiju", timeout)
                clock[0], self.returncode = max(clock[0], whole_seconds), -15
        runner, engine, group = ProcessRunner(), Engine(), Group()
        runner._groups[engine] = group
        with mock.patch.multiple(process, time=SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep),
                                 sys=SimpleNamespace(platform="linux")), \
                mock.patch.object(process.os, "killpg", lambda pid, number: sent.append(number), create=True), \
                mock.patch.object(process.signal, "SIGKILL", 9, create=True):
            runner._stop(engine)
        self.assertTrue(group.stopped)
        self.assertEqual(engine.returncode, -15)
        return clock[0], sent

    def test_a_program_that_ends_at_once(self):
        self.assertEqual(self.stop(group_seconds=0.1, whole_seconds=0.1)[1], [signal.SIGTERM])

    def test_a_program_of_one_thread_that_lets_go_of_much_memory(self):
        seconds, sent = self.stop(group_seconds=20, whole_seconds=20)
        self.assertEqual(sent, [signal.SIGTERM, 9])
        self.assertLess(seconds, 21)

    def test_a_program_whose_first_thread_ends_before_the_last(self):
        self.assertEqual(self.stop(group_seconds=0.1, whole_seconds=20), (20, [signal.SIGTERM]))


if __name__ == "__main__":
    unittest.main()
