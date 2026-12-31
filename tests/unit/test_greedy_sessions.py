"""Frontier v2 sessions: same answers and protocol files as per-request workers.

Synthetic workers only; the native v1/v2 comparison against monolithic Kaiju is
the separate Linux harness (tests/runtime/run_linux_greedy_jobs.py).
"""
from collections import deque
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest

import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from metapool.platform.process import ProcessCancelled, ProcessRunner, SessionProtocolError
from metapool.results import greedy_replay as greedy
import test_greedy_replay as base
from test_greedy_replay import ALPHABET, FakeAdapter


class FakeSession:
    def __init__(self, adapter, index):
        self.adapter, self.index, self.closed, self.aborted = adapter, index, False, None
        self.load_seconds = 0.0

    def run(self, *, requests, response, max_bytes, max_line):
        assert not self.closed
        self.adapter.run_frontier(index=self.index, requests=Path(requests), response=Path(response), log_prefix=None)
        self.adapter.session_requests.append(Path(self.index).stem)

    def close(self):
        if self.adapter.fail_close:
            raise RuntimeError("worker exited with an error")
        self.closed = True

    def abort(self, error=None):
        self.closed, self.aborted = True, error


class SessionAdapter(FakeAdapter):
    frontier_sessions = True
    greedy_keep_protocol = True  # these tests compare the protocol files byte for byte

    def __init__(self, records, *, budget=None, fail_close=False, **kwargs):
        super().__init__(records, **kwargs)
        self.runner = SimpleNamespace(memory_limit_mb=budget)
        self.fail_close, self.sessions, self.session_requests = fail_close, [], []

    def open_frontier_session(self, *, index, log_prefix):
        session = FakeSession(self, index)
        self.sessions.append(session)
        return session


class MemorySession(FakeSession):
    """A session answering in memory, like adapter.FrontierSession.answer."""
    def answer(self, request, *, max_bytes, max_line):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            requests, response = Path(folder) / "requests.tsv", Path(folder) / "response.tsv"
            requests.write_bytes(request)
            self.run(requests=requests, response=response, max_bytes=max_bytes, max_line=max_line)
            self.adapter.answers += 1
            return response.read_bytes()


class MemorySessionAdapter(SessionAdapter):
    greedy_keep_protocol = False

    def __init__(self, records, **kwargs):
        super().__init__(records, **kwargs)
        self.answers = 0

    def open_frontier_session(self, *, index, log_prefix):
        session = MemorySession(self, index)
        self.sessions.append(session)
        return session


class PipelinedSession(MemorySession):
    """send()/receive() like adapter.FrontierSession: answers queued in request order."""
    def __init__(self, adapter, index):
        super().__init__(adapter, index)
        self.queued = deque()

    def send_many(self, requests):
        for request in requests:
            self.queued.append(self.answer(request, max_bytes=1 << 30, max_line=1 << 20))
        self.adapter.in_flight = max(self.adapter.in_flight, len(self.queued))

    def receive(self, request, *, max_bytes, max_line):
        return self.queued.popleft()


class PipelinedSessionAdapter(MemorySessionAdapter):
    def __init__(self, records, **kwargs):
        super().__init__(records, **kwargs)
        self.in_flight = 0

    def open_frontier_session(self, *, index, log_prefix):
        session = PipelinedSession(self, index)
        self.sessions.append(session)
        return session


def protocol_files(state):
    folder = Path(str(state) + ".frontier")
    return {path.name: path.read_bytes() for path in sorted(folder.glob("*.tsv"))}


class GreedySessionReplayTests(unittest.TestCase):
    # Reuse only the synthetic reference/preparation helpers, not their tests.
    setUp, path, reference = base.GreedyReplayTests.setUp, base.GreedyReplayTests.path, base.GreedyReplayTests.reference
    prepare, run_replay = base.GreedyReplayTests.prepare, base.GreedyReplayTests.run_replay

    def compare(self, records, objects, session_adapter, profile=None):
        reference, indexes, grouped = self.reference(records)
        prepared, _ = self.prepare(reference, objects, profile=profile)
        plain = FakeAdapter(grouped)
        one = self.run_replay(reference, indexes, prepared, plain)
        session_adapter.records = grouped
        two = self.run_replay(reference, indexes, prepared, session_adapter)
        self.assertEqual(one[1:4], two[1:4])
        self.assertEqual(protocol_files(one[4]), protocol_files(two[4]))
        self.assertEqual(plain.calls, session_adapter.calls)
        self.assertEqual((one[0].request_count, one[0].part_request_count), (two[0].request_count, two[0].part_request_count))
        return one[0], two[0]

    def test_sessions_give_identical_rows_scores_coverage_and_protocol_files(self):
        records = [("a", "p_110", ALPHABET), ("b", "q_210", ALPHABET), ("b", "r_111", ALPHABET[3:])]
        adapter = SessionAdapter(None)
        plain, sessions = self.compare(records, [("x", [ALPHABET]), ("short", None), ("y", [ALPHABET[2:]])], adapter)
        self.assertEqual((plain.transport, plain.resident_parts), ("file-per-request", 0))
        self.assertEqual((sessions.transport, sessions.resident_parts), ("session", 2))
        self.assertEqual(len(adapter.sessions), 2)
        self.assertTrue(all(session.closed and session.aborted is None for session in adapter.sessions))
        # Every request still went to every part, in the selected order.
        self.assertEqual(adapter.session_requests, ["a", "b"] * sessions.request_count)

    def test_in_memory_answers_match_files_and_leave_no_protocol_files(self):
        records = [("a", "p_110", ALPHABET), ("b", "q_210", ALPHABET), ("b", "r_111", ALPHABET[3:])]
        objects = [("x", [ALPHABET]), ("short", None), ("y", [ALPHABET[2:]])]
        reference, indexes, grouped = self.reference(records)
        prepared, _ = self.prepare(reference, objects)
        files = self.run_replay(reference, indexes, prepared, SessionAdapter(grouped))
        memory_adapter = MemorySessionAdapter(grouped)
        memory = self.run_replay(reference, indexes, prepared, memory_adapter)
        self.assertEqual(files[1:4], memory[1:4])
        self.assertEqual((files[0].request_count, files[0].part_request_count),
                         (memory[0].request_count, memory[0].part_request_count))
        self.assertEqual(protocol_files(memory[4]), {})
        self.assertGreater(memory_adapter.answers, 0)

    def test_pipelined_sessions_give_identical_rows_scores_and_coverage(self):
        records = [("a", "p_110", ALPHABET), ("b", "q_210", ALPHABET), ("b", "r_111", ALPHABET[3:]),
                   ("b", "s_112", ALPHABET[:12] + "W")]
        objects = [("x", [ALPHABET]), ("short", None), ("y", [ALPHABET[2:]]), ("z", [ALPHABET[:13]]),
                   ("w", [ALPHABET[5:], ALPHABET[:9]])]
        profile = base.KaijuProfile(mode="greedy", mismatches=1, min_length=7, min_score=10, max_evalue=1e20)
        reference, indexes, grouped = self.reference(records)
        prepared, _ = self.prepare(reference, objects, profile=profile)
        files = self.run_replay(reference, indexes, prepared, FakeAdapter(grouped))
        adapter = PipelinedSessionAdapter(grouped)
        piped = self.run_replay(reference, indexes, prepared, adapter)
        self.assertEqual(files[1:4], piped[1:4])
        self.assertEqual((files[0].request_count, files[0].part_request_count),
                         (piped[0].request_count, piped[0].part_request_count))
        self.assertGreater(adapter.in_flight, 1)
        self.assertGreater(piped[0].lockstep_objects, 1)
        self.assertEqual(protocol_files(piped[4]), {})

    def test_memory_budget_keeps_only_an_ordered_prefix_resident(self):
        records = [("a", "p_110", ALPHABET), ("b", "q_210", ALPHABET)]
        adapter = SessionAdapter(None, budget=greed_budget())
        _, sessions = self.compare(records, [("x", [ALPHABET])], adapter)
        self.assertEqual(sessions.resident_parts, 1)
        self.assertEqual(set(adapter.session_requests), {"a"})
        self.assertEqual(sum(call[0] == "b" for call in adapter.calls), sessions.request_count)

    def test_lockstep_loads_each_part_once_per_batch_with_identical_answers(self):
        records = [("a", "p_110", ALPHABET), ("b", "q_210", ALPHABET), ("c", "r_111", ALPHABET[3:]),
                   ("c", "s_112", ALPHABET[:12] + "W")]
        objects = [("x", [ALPHABET]), ("short", None), ("y", [ALPHABET[2:]]), ("z", [ALPHABET[:13]]),
                   ("w", [ALPHABET[5:], ALPHABET[:9]])]
        profile = base.KaijuProfile(mode="greedy", mismatches=1, min_length=7, min_score=10, max_evalue=1e20)
        reference, indexes, grouped = self.reference(records)
        prepared, _ = self.prepare(reference, objects, profile=profile)
        one = self.run_replay(reference, indexes, prepared, FakeAdapter(grouped))
        adapter = SessionAdapter(grouped)
        adapter.greedy_resident_budget_mb = 0  # nothing stays loaded -> lockstep
        two = self.run_replay(reference, indexes, prepared, adapter)
        self.assertEqual(one[1:4], two[1:4])
        summary = two[0]
        self.assertEqual((summary.resident_parts, summary.lockstep_objects), (0, len(objects)))
        self.assertEqual((one[0].request_count, one[0].part_request_count),
                         (summary.request_count, summary.part_request_count))
        # Batches = the longest per-object request sequence; one load per part per batch.
        self.assertEqual(summary.index_loads, len(adapter.sessions))
        longest = max(row["queries"] for row in two[3])
        self.assertEqual(len(adapter.sessions), longest * 3)
        self.assertLess(len(adapter.sessions), summary.part_request_count)
        self.assertTrue(all(session.closed and session.aborted is None for session in adapter.sessions))
        self.assertEqual(per_object_protocol(one[4]), per_object_protocol(two[4]))

    def test_failed_answer_or_close_publishes_nothing_and_stops_sessions(self):
        reference, indexes, grouped = self.reference([("a", "p_110", ALPHABET), ("b", "q_210", ALPHABET)])
        prepared, _ = self.prepare(reference, [("x", [ALPHABET])])
        def remove_z(kind, part, text):
            return "".join(line for line in text.splitlines(True) if not (kind == "A" and part == "b" and line.startswith("Z\t")))
        broken = SessionAdapter(grouped, corrupt=remove_z)
        target = self.path("failed.tsv")
        with self.assertRaises(greedy.GreedyReplayError):
            greedy.run_greedy_parts(prepared, reference, indexes, broken, target, self.path("failed.sqlite"))
        self.assertFalse(target.exists())
        self.assertTrue(all(session.closed and session.aborted is not None for session in broken.sessions))
        failing = SessionAdapter(grouped, fail_close=True)
        target = self.path("failed.tsv")
        with self.assertRaisesRegex(RuntimeError, "exited with an error"):
            greedy.run_greedy_parts(prepared, reference, indexes, failing, target, self.path("failed.sqlite"))
        self.assertFalse(target.exists())

    def test_changed_resident_index_is_rejected(self):
        reference, indexes, grouped = self.reference([("a", "p_110", ALPHABET)])
        prepared, _ = self.prepare(reference, [("x", [ALPHABET])])
        class Touching(SessionAdapter):
            def run_frontier(self, **kwargs):
                super().run_frontier(**kwargs)
                path = Path(kwargs["index"])
                path.write_bytes(path.read_bytes())  # same bytes, new file identity/mtime
                import os
                os.utime(path, ns=(1, 1))
        target = self.path("failed.tsv")
        with self.assertRaisesRegex(greedy.GreedyReplayError, "index changed"):
            greedy.run_greedy_parts(prepared, reference, indexes, Touching(grouped), target, self.path("failed.sqlite"))
        self.assertFalse(target.exists())


def per_object_protocol(state):
    """Each object's ordered requests and every part's answer, without round numbers."""
    from contextlib import closing
    import sqlite3
    folder = Path(str(state) + ".frontier")
    result = {}
    with closing(sqlite3.connect(state)) as db:
        for number, object_id in db.execute("SELECT round,object FROM requests ORDER BY round"):
            key = f"q{number:08d}".encode()
            files = sorted(folder.glob(f"{number:08d}.*.tsv"))
            result.setdefault(object_id, []).append(
                [(path.name[9:], path.read_bytes().replace(key, b"KEY")) for path in files])
    return result


def greed_budget():
    # Two tiny indexes; per resident worker the plan adds SESSION_OVERHEAD_MB.
    return greedy.SESSION_OVERHEAD_MB * 1.5


# A minimal line worker: ready row, then for "ID n" n rows and a Z row.
WORKER = r"""
import sys
out = sys.stdout.buffer
out.write(b"R\tready\n"); out.flush()
for line in sys.stdin.buffer:
    key, count = line.split()
    if key == b"die":
        sys.exit(3)
    if key == b"extra":
        out.write(b"Z\textra\nX\textra\n"); out.flush(); continue
    for n in range(int(count)):
        out.write(b"E\t" + key + b"\t" + str(n).encode() + b"\n")
    out.write(b"Z\t" + key + b"\n"); out.flush()
"""
READY = "import sys\nsys.stdout.buffer.write(b'R\\tready\\n')\nsys.stdout.buffer.flush()\n"


class EngineSessionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def open(self, runner=None):
        runner = runner or ProcessRunner()
        return runner, runner.open_session([sys.executable, "-I", "-c", WORKER], cwd=self.root,
                                           stderr=self.root / "worker.stderr.log", ready=b"R\tready\n")

    def ask(self, session, key, count, **limits):
        sink = (self.root / f"{key}.tsv").open("wb")
        try:
            session.exchange(f"{key} {count}\n".encode(), f"Z\t{key}\n".encode(), sink,
                             max_bytes=limits.get("max_bytes", 1 << 20), max_line=limits.get("max_line", 1024))
        finally:
            sink.close()
        return (self.root / f"{key}.tsv").read_bytes()

    def test_many_framed_answers_then_clean_exit(self):
        records = []
        runner, session = self.open()
        runner.record_session = records.append
        self.assertIsNotNone(session.load_seconds)
        self.assertEqual(self.ask(session, "q1", 2), b"E\tq1\t0\nE\tq1\t1\nZ\tq1\n")
        self.assertEqual(self.ask(session, "q2", 0), b"Z\tq2\n")
        session.close()
        self.assertEqual(session.process.returncode, 0)
        self.assertEqual((records[0]["requests"], records[0]["error"]), (2, None))
        self.assertFalse(runner._sessions)

    def test_pipelined_requests_are_answered_in_order(self):
        runner, session = self.open()
        keys = [(f"p{n}", n % 4) for n in range(300)]  # more than one pipe buffer of answers
        for key, count in keys[:5]:
            session.send(f"{key} {count}\n".encode())
        session.send_many([f"{key} {count}\n".encode() for key, count in keys[5:]])
        with self.assertRaisesRegex(SessionProtocolError, "exactly one line"):
            session.send_many([b"a 1\n", b"b 1"])
        with self.assertRaisesRegex(SessionProtocolError, "still await"):
            self.ask(session, "q", 0)
        for key, count in keys:
            sink = io.BytesIO()
            session.receive(f"Z\t{key}\n".encode(), sink, max_bytes=1 << 20, max_line=1024)
            self.assertEqual(sink.getvalue(), b"".join(f"E\t{key}\t{n}\n".encode() for n in range(count))
                             + f"Z\t{key}\n".encode())
        with self.assertRaisesRegex(SessionProtocolError, "awaits"):
            session.receive(b"Z\tnone\n", io.BytesIO(), max_bytes=1 << 20, max_line=1024)
        self.assertEqual(self.ask(session, "q", 1), b"E\tq\t0\nZ\tq\n")
        session.close()
        self.assertEqual(session.requests, 301)

    def test_limits_early_exit_and_unsolicited_rows_are_errors(self):
        for key, count, limits, message in (("big", 50, {"max_bytes": 64}, "byte limit"),
                                            ("die", 0, {}, "closed its output"),
                                            ("extra", 0, {}, "after its completion")):
            runner, session = self.open()
            with self.assertRaisesRegex(SessionProtocolError, message):
                self.ask(session, key, count, **limits)
            session.abort()
            self.assertFalse(runner._sessions)

    def test_bad_ready_line_and_cancellation(self):
        runner = ProcessRunner()
        with self.assertRaisesRegex(SessionProtocolError, "readiness"):
            runner.open_session([sys.executable, "-I", "-c", WORKER], cwd=self.root,
                                stderr=self.root / "x.log", ready=b"R\tother\n")
        self.assertFalse(runner._sessions)
        runner, session = self.open()
        sleeper = [sys.executable, "-I", "-c", READY + "sys.stdin.readline()\nimport time\ntime.sleep(60)\n"]
        slow = runner.open_session(sleeper, cwd=self.root, stderr=self.root / "s.log", ready=b"R\tready\n")
        timer = threading.Timer(0.3, runner.cancel)
        timer.start()
        try:
            with self.assertRaises(ProcessCancelled), (self.root / "slow.tsv").open("wb") as sink:
                slow.exchange(b"q 1\n", b"Z\tq\n", sink, max_bytes=100, max_line=100)
        finally:
            timer.cancel()
            slow.abort()
            session.abort()
        self.assertIsNotNone(slow.process.returncode)
        self.assertFalse(runner._sessions)

    def test_failed_exit_status_is_reported_on_close(self):
        runner = ProcessRunner()
        code = READY + "sys.stdin.read()\nsys.exit(4)\n"
        session = runner.open_session([sys.executable, "-I", "-c", code], cwd=self.root,
                                      stderr=self.root / "f.log", ready=b"R\tready\n")
        with self.assertRaises(subprocess.CalledProcessError):
            session.close()
        self.assertFalse(runner._sessions)

    def test_a_stop_while_the_session_ends_or_is_asked_is_a_stop(self):
        # «Stop» ends the engine by a signal whatever it does just then; the job was «failed», with the whole command as the reason
        ends_slowly = READY + "sys.stdin.read()\nimport time\ntime.sleep(60)\n"
        said_all = READY + "sys.stdin.read()\nimport os, time\nos.close(1)\ntime.sleep(60)\n"   # its output is over, it is not
        for name, code in (("ends slowly", ends_slowly), ("has said all", said_all)):
            with self.subTest(name):
                runner = ProcessRunner()
                session = runner.open_session([sys.executable, "-I", "-c", code], cwd=self.root,
                                              stderr=self.root / "stop.log", ready=b"R\tready\n")
                timer = threading.Timer(0.35, runner.cancel)
                timer.start()
                try:
                    with self.assertRaises(ProcessCancelled):
                        session.close()
                finally:
                    timer.cancel()
                self.assertTrue(session.process.returncode)
                self.assertFalse(runner._sessions)
        runner, session = self.open()
        runner.cancel()
        with self.assertRaises(ProcessCancelled):
            session.send(b"q 1\n")
        session.abort()
        self.assertFalse(runner._sessions)

    def test_a_stop_at_the_very_end_of_the_waiting_is_a_stop(self):
        # the engine has had all its time to end, and «Stop» comes as it is looked at for the last time
        for name, code in (("its output", READY + "sys.stdin.read()\nimport time\ntime.sleep(60)\n"),
                           ("its end", READY + "sys.stdin.read()\nimport os, time\nos.close(1)\ntime.sleep(60)\n")):
            for stopped in (True, False):
                with self.subTest(name, stopped=stopped):
                    runner = ProcessRunner()
                    session = runner.open_session([sys.executable, "-I", "-c", code], cwd=self.root,
                                                  stderr=self.root / "late.log", ready=b"R\tready\n", close_seconds=0.6)
                    get, exited, began = session._chunks.get, runner._exited, time.monotonic()

                    def late(answer):
                        if stopped and time.monotonic() - began > 0.6:
                            runner.cancel_event.set()
                        return answer

                    def wait_for_output(timeout):
                        try:
                            return get(timeout=timeout)
                        finally:
                            late(None)
                    if name == "its output":
                        session._chunks.get = wait_for_output
                    else:
                        runner._exited = lambda process: late(exited(process))
                    with self.assertRaises(ProcessCancelled if stopped else subprocess.TimeoutExpired):
                        session.close()
                    self.assertFalse(runner._sessions)


if __name__ == "__main__":
    unittest.main()
