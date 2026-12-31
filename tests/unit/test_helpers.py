"""Python work in processes of its own (runtime/helpers.py): the answers are the tasks' own and in their order, a
failure is the first one and keeps its kind, and nothing goes on once the job has ended, however it ended.

The processes are real, so most of these tests run on Linux only; inside WSL: PYTHONPATH=src python3 -B <this file>."""
import ast
import errno
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch

import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)
from metapool.engines.kaiju import registry
from metapool.platform.process import HELPER_MARK, ProcessCancelled, stop_left_behind
from metapool.runtime import helpers
from metapool.runtime.helpers import Here, Helpers, Setup, how_many, python_command, start
from metapool.runtime.store import JobError

SOURCE = Path(helpers.__file__).resolve().parents[2]
TASKS = '''
import errno, os, signal, sys, time
from metapool.engines.kaiju import registry
from metapool.platform.process import ProcessRunner
from metapool.runtime.store import JobError

class Odd(Exception):
    def __init__(self, one, two):
        super().__init__("%s and %s" % (one, two))   # cannot be made again from its text

def setup(context, folder, engine=None):
    runner = ProcessRunner(cancel_event=context.cancel_event)
    def work(kind, *task):
        *task, check = task
        if kind == "square":
            time.sleep(task[1] if len(task) > 1 else 0)
            return task[0] ** 2, os.getpid()
        if kind == "job error":
            raise JobError("no more of it")
        if kind == "full disk":
            raise OSError(errno.ENOSPC, "No space left on device", "/a/b")
        if kind == "odd":
            raise Odd(1, 2)
        if kind == "print":
            print("this goes to the log", flush=True)
            sys.stdout.write("and this")
            return os.read(0, 10)                    # nothing: the tasks are not here
        if kind == "wait":
            for _ in range(600):
                check()
                time.sleep(0.1)
        if kind == "engine":
            open(os.path.join(folder, "engine-runs-" + str(task[0])), "w").close()
            runner.run([*engine, "/bin/bash", "-c", "sleep 300; true", os.path.join(folder, "reads.fna")], cwd="/",
                       stdout=os.path.join(folder, "out-%s" % task[0]), stderr=os.path.join(folder, "err-%s" % task[0]))
        if kind == "deaf":                           # neither Stop nor SIGTERM reaches it
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            open(os.path.join(folder, "deaf"), "w").close()
            time.sleep(300)
        if kind == "digest":
            return registry.sha256_file(task[0])
        if kind == "big":
            return b"x" * task[0]
        if kind == "die":
            os._exit(7)
    return work

def no_setup(context):
    raise JobError("it cannot begin")
'''


def running(folder: Path) -> list[str]:
    """The command lines of the living processes that name a file in `folder`."""
    found = []
    for path in Path("/proc").iterdir():
        if path.name.isdecimal() and int(path.name) != os.getpid():
            try:
                line = (path / "cmdline").read_bytes()
                state = (path / "stat").read_text().rpartition(")")[2].split()[0]
            except OSError:
                continue
            if (str(folder) + "/").encode() in line and state not in "ZX":
                found.append(line.replace(b"\0", b" ").decode("utf-8", "replace"))
    return found


class OwnPythonTests(unittest.TestCase):
    """The bundled Python of Linux starts by its launcher, with the libraries it was made with. Started without
    it, it takes the system's: older ones (Debian 12, Ubuntu 22.04) refuse it, and the counting of an analysis in turns,
    a pool of Python's own `multiprocessing`, began it again for ever."""

    def test_this_python_is_started_by_its_launcher(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            (home / "bin").mkdir()
            with patch.object(sys, "executable", str(home / "bin" / "python3.12")):
                self.assertEqual(python_command(), [str(home / "bin" / "python3.12")])      # one without a launcher
                (home / "launch-python").write_text("", encoding="utf-8")
                self.assertEqual(python_command(), [str(home / "launch-python")])

    def test_nothing_starts_it_any_other_way(self):
        root, named, pools = SOURCE.parent, set(), set()
        for path in [*(root / "src").rglob("*.py"), *(root / "scripts").rglob("*.py")]:
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
                if isinstance(node, ast.Attribute) and node.attr == "executable" and ast.unparse(node.value) == "sys":
                    named.add(path.relative_to(root).as_posix())
                names = ([alias.name for alias in node.names] + [getattr(node, "module", None) or ""]
                         if isinstance(node, (ast.Import, ast.ImportFrom)) else [getattr(node, "attr", "")])
                if any(name.split(".")[0] in {"multiprocessing", "ProcessPoolExecutor"} for name in names):
                    pools.add(path.relative_to(root).as_posix())
        self.assertEqual(pools, set())
        self.assertEqual(named, {
            "src/metapool/runtime/helpers.py",          # python_command itself
            "src/metapool/runtime/wsl_worker.py",       # what the worker says of the Python it runs in; starts nothing
            "src/metapool/gui/start.py",                # the windows run in a Python with Tk: the system's, or Windows' own
            "scripts/build_cutadapt.py", "scripts/build_itsx.py", "scripts/bundle_linux_python.py",      # at a build, with the system's Python
            "scripts/verify_windows_portable.py"})                               # Windows


class HowManyTests(unittest.TestCase):
    def test_the_processors_the_memory_and_the_tasks_each_bound_them(self):
        with patch.object(sys, "platform", "linux"), patch.dict(os.environ):
            os.environ.pop("METAPOOL_HELPERS", None)
            self.assertEqual(how_many(10_000, 16, most=16, budget_mb=65_536, task_mb=96), 16)
            self.assertEqual(how_many(10_000, 40, most=16, budget_mb=65_536, task_mb=96), 16)
            self.assertEqual(how_many(10_000, 4, most=16, budget_mb=65_536, task_mb=96), 4)
            self.assertEqual(how_many(10_000, 16, most=16, budget_mb=512, task_mb=96), 5)
            self.assertEqual(how_many(10_000, 16, most=16, budget_mb=128, task_mb=96), 1)
            self.assertEqual(how_many(10_000, 16, most=16, budget_mb=64, task_mb=96), 1)
            self.assertEqual(how_many(10_000, 16, most=16), 16)
            self.assertEqual(how_many(39, 16, most=16, budget_mb=4096, task_mb=96), 4)      # not worth starting more
            self.assertEqual([how_many(count, 16, most=16) for count in (0, 1, 15, 16)], [1, 1, 1, 2])
            os.environ["METAPOOL_HELPERS"] = "3"
            self.assertEqual([how_many(count, 16, most=16) for count in (0, 2, 100)], [1, 2, 3])
            os.environ["METAPOOL_HELPERS"] = "many"
            with self.assertRaisesRegex(JobError, "METAPOOL_HELPERS"):
                how_many(100, 16, most=16)

    def test_elsewhere_than_on_linux_the_work_is_done_here(self):
        with patch.object(sys, "platform", "win32"):
            self.assertEqual(how_many(10_000, 16, most=16), 1)

    def test_here_does_each_task_where_it_is_given(self):
        done = []

        def work(number, check):
            check()
            if number == 3:
                raise JobError("the third")
            done.append(number)
            return number * 10
        here = Here(work)
        self.assertEqual([here.submit(number).result() for number in (1, 2)], [10, 20])
        with self.assertRaisesRegex(JobError, "the third"):
            here.submit(3)
        here.wait()
        here.close()
        here.abort()
        self.assertEqual(done, [1, 2])

        def stopped():
            raise ProcessCancelled("stopped")
        with self.assertRaises(ProcessCancelled):
            Here(work, stopped).submit(4)


@unittest.skipUnless(sys.platform == "linux", "Linux processes")
class HelpersTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        base = Path(self.temporary.name).resolve()
        self.modules, self.job = base / "modules", base / "work" / "20261223-000000-abc"
        self.modules.mkdir()
        self.job.mkdir(parents=True)
        (self.modules / "tasks_for_helpers.py").write_text(TASKS, encoding="utf-8")
        # a program of one of MetaPool's packages, as platform.process knows them (test_left_behind.py)
        package = base / "engines" / "an-engine"
        (package / "runtime").mkdir(parents=True)
        (package / "engine.json").write_text("{}")
        self.loader = package / "runtime" / "ld-linux-x86-64.so.2"
        shutil.copy(Path("/lib64/ld-linux-x86-64.so.2").resolve(), self.loader)
        self.log = base / "helpers.log"
        self.addCleanup(stop_left_behind, self.job)

    def setup_of(self, function="setup", *arguments, known=()):
        return Setup("tasks_for_helpers", function, arguments or (str(self.job), [str(self.loader)]), known,
                     (str(self.modules),))

    def helpers(self, count, check=lambda: None, **changes):
        group = Helpers(count, self.setup_of(**changes), folder=self.job, log=self.log, check=check)
        self.addCleanup(group.abort)
        return group

    def until(self, condition, seconds=20):
        end = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), end, "It did not happen in time")
            time.sleep(0.02)

    def test_the_answers_are_in_the_order_of_the_tasks_whoever_does_them(self):
        group = self.helpers(4)
        self.assertEqual(len(running(self.job)), 4)
        # every third task is slow: the ones after it are answered first, by others
        futures = [group.submit("square", number, 0.05 if number % 3 == 0 else 0) for number in range(60)]
        group.wait()
        self.assertEqual([future.result()[0] for future in futures], [number ** 2 for number in range(60)])
        self.assertEqual(len({future.result()[1] for future in futures}), 4)
        members = [helper.process for helper in group._members]
        group.close()
        self.assertEqual([process.returncode for process in members], [0] * 4)
        self.assertEqual(running(self.job), [])
        self.assertEqual(self.log.read_text(), "")

    def test_an_answer_larger_than_a_pipe_holds(self):
        group = self.helpers(2)
        futures = [group.submit("big", 300_000 + number) for number in range(12)]
        group.wait()
        self.assertEqual([len(future.result()) for future in futures], [300_000 + number for number in range(12)])
        group.close()

    def test_a_failure_keeps_its_kind_and_ends_the_others(self):
        for kind, expected, text in (("job error", JobError, "no more of it"), ("full disk", OSError, "No space left"),
                                     ("odd", JobError, "Odd: 1 and 2")):
            with self.subTest(kind=kind):
                group = self.helpers(3)
                group.submit("wait")
                group.submit(kind)
                with self.assertRaisesRegex(expected, text) as caught:
                    group.wait()
                if kind == "full disk":
                    self.assertEqual((caught.exception.errno, caught.exception.filename), (errno.ENOSPC, "/a/b"))
                started = time.monotonic()
                group.abort()
                self.assertLess(time.monotonic() - started, 5)
                self.assertEqual(running(self.job), [])
        self.assertIn("no more of it", self.log.read_text())      # where it happened, for whoever reads the log

    def test_a_full_disk_is_told_though_the_log_cannot_be_written(self):
        """The log is on the job's own disk. Found by check_helpers.py --cases full: the note of the failure failed in
        its turn, the helper ended, and the job said so instead of that the disk is full."""
        group = Helpers(2, self.setup_of(), folder=self.job, log=Path("/dev/full"))
        self.addCleanup(group.abort)
        group.submit("wait")
        group.submit("full disk")
        with self.assertRaises(OSError) as raised:
            group.wait()
        self.assertEqual(raised.exception.errno, errno.ENOSPC)
        members = [helper.process for helper in group._members]
        group.abort()
        self.assertEqual([process.returncode for process in members], [0, 0])
        self.assertEqual(running(self.job), [])

    def test_what_the_work_prints_is_not_taken_for_an_answer(self):
        group = self.helpers(1)
        futures = [group.submit("print"), group.submit("square", 3)]
        group.wait()
        self.assertEqual((futures[0].result(), futures[1].result()[0]), (b"", 9))
        group.close()
        self.assertIn("this goes to the log\nand this", self.log.read_text())

    def test_stop_ends_the_helpers_and_their_engines(self):
        stopped = []

        def check():
            if stopped:
                raise ProcessCancelled("stopped by the test")
        group = self.helpers(3, check)
        futures = [group.submit("engine", number) for number in range(3)] + [group.submit("square", 1)]
        self.until(lambda: sum("sleep 300" in line for line in running(self.job)) >= 3)
        stopped.append(True)
        with self.assertRaisesRegex(ProcessCancelled, "stopped by the test"):
            group.wait()
        started = time.monotonic()
        group.abort()
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual(running(self.job), [])
        self.assertFalse(any(future.done() for future in futures))
        group.abort()                                             # once more changes nothing

    def test_a_helper_that_does_not_end_is_killed_and_its_engine_with_it(self):
        with patch.object(helpers, "STOP_SECONDS", 1.0):
            group = self.helpers(2)
            group.submit("deaf")
            group.submit("engine", 1)
            self.until(lambda: (self.job / "deaf").exists() and any("sleep 300" in line for line in running(self.job)))
            group.abort()
        self.assertEqual(running(self.job), [])

    def test_a_helper_killed_by_the_kernel_is_said_and_its_engine_is_stopped(self):
        group = self.helpers(2)
        group.submit("engine", 1)
        self.until(lambda: any("sleep 300" in line for line in running(self.job)))
        victim = group._members[0]
        os.kill(victim.process.pid, signal.SIGKILL)               # as the kernel does when memory runs out
        with self.assertRaisesRegex(JobError, r"ended unexpectedly \(exit code -9\).*helpers\.log"):
            group.wait()
        self.assertTrue(any("sleep 300" in line for line in running(self.job)))       # nobody told the engine yet
        group.abort()
        self.assertEqual(running(self.job), [])
        group = self.helpers(2)
        group.submit("die")
        with self.assertRaisesRegex(JobError, r"exit code 7"):
            group.wait()
        group.abort()

    def test_when_the_program_is_killed_outright_nothing_of_the_job_goes_on(self):
        script = Path(self.temporary.name) / "parent.py"
        script.write_text(textwrap.dedent(f"""
            import sys, time
            sys.path.insert(0, {str(SOURCE)!r})
            from pathlib import Path
            from metapool.runtime.helpers import Helpers, Setup
            group = Helpers(3, Setup("tasks_for_helpers", "setup", ({str(self.job)!r}, [{str(self.loader)!r}]), (),
                                     ({str(self.modules)!r},)), folder=Path({str(self.job)!r}), log=Path({str(self.log)!r}))
            group.submit("engine", 1)
            group.submit("wait")
            print("on", flush=True)
            time.sleep(300)
        """), encoding="utf-8")
        parent = subprocess.Popen([sys.executable, "-B", str(script)], stdout=subprocess.PIPE, text=True)
        self.assertEqual(parent.stdout.readline(), "on\n")
        self.until(lambda: len(running(self.job)) == 4)           # three helpers and the engine of one
        parent.kill()
        parent.wait()
        parent.stdout.close()
        self.until(lambda: not running(self.job), 10)

    def test_a_job_resumed_at_once_stops_a_helper_that_is_still_there(self):
        group = self.helpers(1)
        group.submit("deaf")
        self.until(lambda: (self.job / "deaf").exists())
        self.assertTrue(HELPER_MARK in running(self.job)[0])
        self.assertEqual(stop_left_behind(self.job.parent / "20261223-000000-abcd"), [])     # another job's
        self.assertEqual(len(running(self.job)), 1)
        self.assertEqual(len(stop_left_behind(self.job, seconds=0.5)), 1)
        self.assertEqual(running(self.job), [])
        group.abort()

    def test_a_setup_that_fails_leaves_the_work_to_this_process(self):
        def work(number, check):
            return number + 1
        workers = start(4, self.setup_of("no_setup", *()), work, folder=self.job, log=self.log)
        self.assertIsInstance(workers, Here)
        self.assertEqual(workers.submit(1).result(), 2)
        self.assertEqual(running(self.job), [])
        self.assertIn("The work is done in one process.", self.log.read_text())
        with patch.object(helpers.subprocess, "Popen", side_effect=BlockingIOError(11, "No more processes")):
            self.assertIsInstance(start(4, self.setup_of(), work, folder=self.job, log=self.log), Here)
        self.assertIn("No more processes", self.log.read_text())
        self.assertIsInstance(start(1, self.setup_of(), work, folder=self.job, log=self.log), Here)
        # the note itself cannot be written (the job's disk is full, its folder is gone): the work still goes on here
        with patch.object(helpers.subprocess, "Popen", side_effect=BlockingIOError(11, "No more processes")):
            for log in (Path("/dev/full"), self.job / "gone" / "helpers.stderr.log"):
                with self.subTest(log=str(log)):
                    workers = start(4, self.setup_of(), work, folder=self.job, log=log)
                    self.assertIsInstance(workers, Here)
                    self.assertEqual(workers.submit(1).result(), 2)

        def stopped():
            raise ProcessCancelled("stopped while they start")
        with self.assertRaises(ProcessCancelled):                 # a Stop is not a reason to go on alone
            start(4, self.setup_of(), work, folder=self.job, log=self.log, check=stopped)
        self.assertEqual(running(self.job), [])

    def test_a_helper_knows_the_digests_its_parent_has_read(self):
        large = Path(self.temporary.name) / "part.fmi"
        large.write_bytes(b"an index")
        key = registry._identity_key(large)
        with patch.dict(registry._HASHED, {key: "d" * 64}):
            known, unread = registry.known_digests([large, self.log if self.log.exists() else self.loader])
        self.assertEqual(known, ((key, "d" * 64),))
        self.assertEqual(unread, self.loader.stat().st_size)
        group = self.helpers(1, known=known)
        first = group.submit("digest", str(large))
        group.wait()
        self.assertEqual(first.result(), "d" * 64)                # not read again
        large.write_bytes(b"another!")                            # the same size: its times tell
        second = group.submit("digest", str(large))
        group.wait()
        self.assertEqual(second.result(), registry._read_sha256(large))
        group.close()


if __name__ == "__main__":
    unittest.main()
