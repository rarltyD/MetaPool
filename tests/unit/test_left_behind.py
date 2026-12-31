"""Engines left running by a MetaPool that was killed outright are stopped by the run that continues its job
(platform/process.stop_left_behind), and `kill`, a closed terminal and Ctrl+C end a command line alike.

The processes are real, so these tests run on Linux only; inside WSL: PYTHONPATH=src python3 -B <this file>."""
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)
from metapool.platform import process
from metapool.platform.process import ProcessRunner, interrupt, on_stop_signals, restore_signals, stop_left_behind

SOURCE = Path(process.__file__).resolve().parents[2]
# a program whose first thread ends (the bare system call: 60 is exit on x86-64) while another goes on
OUTLIVED = """import ctypes, threading, time
threading.Thread(target=time.sleep, args=(300,)).start()
ctypes.CDLL(None).syscall(60, 0)
"""


@unittest.skipUnless(sys.platform == "linux", "Linux processes")
class LeftBehindTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.job = Path(self.temporary.name).resolve() / "runs" / "20261223-000000-abc"
        self.job.mkdir(parents=True)
        # a package of MetaPool's: every program of one is started by the loader the package keeps
        package = self.job.parents[1] / "engines" / "an-engine"
        (package / "runtime").mkdir(parents=True)
        (package / "engine.json").write_text("{}")
        self.loader = package / "runtime" / "ld-linux-x86-64.so.2"
        shutil.copy(Path("/lib64/ld-linux-x86-64.so.2").resolve(), self.loader)
        self.started = []

    def tearDown(self):
        for child in self.started:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL) if os.getpgid(child.pid) == child.pid else child.kill()
            child.wait()
        self.temporary.cleanup()

    def start(self, script, *arguments, session=True, packaged=True):
        child = subprocess.Popen([*([str(self.loader)] if packaged else []), "/bin/bash", "-c", script,
                                  *map(str, arguments)], start_new_session=session,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.started.append(child)
        time.sleep(0.3)
        return child

    def test_an_engine_of_the_job_and_everything_it_started_is_stopped(self):
        # as a part of Greedy by levels: a shell and its pipeline, only one of which names a file of the job
        engine = self.start("sleep 300 | sleep 301 | (exec sleep 302); true", self.job / "work" / "a.requests")
        members = [found["pid"] for found in process._LinuxGroup(engine.pid, 0).members()]
        self.assertGreaterEqual(len(members), 4)
        other = self.start("sleep 300; true", self.job.parent / "20261223-000000-abcd" / "a.requests")
        near = self.start("sleep 300; true", self.job)              # the folder itself, not a file in it
        stopped = stop_left_behind(self.job)
        self.assertEqual([found["group"] for found in stopped], [engine.pid])
        self.assertIn("a.requests", stopped[0]["command"])
        self.assertIsNotNone(engine.poll())
        alive = [pid for pid in members if (process._linux_process(pid) or {"state": "X"})["state"] not in {"Z", "X"}]
        self.assertEqual(alive, [])
        self.assertEqual((other.poll(), near.poll()), (None, None))
        self.assertEqual(stop_left_behind(self.job), [])            # nothing more

    def test_what_is_not_a_session_of_its_own_is_nobodys_engine(self):
        # `less` or `tail -f` of a log in the user's terminal, or this very process
        reader = self.start("sleep 300; true", self.job / "logs" / "a.log", session=False)
        self.assertEqual(stop_left_behind(self.job), [])
        self.assertIsNone(reader.poll())

    def test_a_program_that_shows_a_file_of_the_job_is_nobodys_engine(self):
        # on Linux itself the window opens a log in a session of its own too, and a resume killed the viewer
        viewer = self.start("sleep 300; true", self.job / "logs" / "a.log", packaged=False)
        # the package's own shell scripts and a loader that lies elsewhere are not enough either
        stray = self.job.parent / "runtime" / self.loader.name
        stray.parent.mkdir()
        shutil.copy(self.loader, stray)
        other = subprocess.Popen([str(stray), "/bin/bash", "-c", "sleep 300; true", str(self.job / "a.log")],
                                 start_new_session=True)
        self.started.append(other)
        time.sleep(0.3)
        self.assertEqual(stop_left_behind(self.job), [])
        self.assertEqual((viewer.poll(), other.poll()), (None, None))

    def test_a_group_whose_number_went_to_another_is_left_alone(self):
        engine = self.start("sleep 300; true", self.job / "a.requests")
        born = process._naming((self.job,))[engine.pid]
        with patch.object(process, "_naming", return_value={engine.pid: dict(born, starttime=born["starttime"] - 5)}):
            self.assertEqual(len(stop_left_behind(self.job)), 1)     # gone since: nothing is signalled
        self.assertIsNone(engine.poll())

    def test_a_program_whose_first_thread_has_ended_is_still_there(self):
        """Linux calls it ended (Z) then. An engine told to end was so taken for gone while its last thread still gave the
        memory of a large index back; and one whose first thread ended by itself was not told to end at all."""
        def begin():
            program = subprocess.Popen([sys.executable, "-c", OUTLIVED], start_new_session=True, stdin=subprocess.DEVNULL)
            self.started.append(program)
            while process._linux_process(program.pid)["state"] != "Z":
                time.sleep(0.01)
            return program
        program = begin()
        self.assertEqual([found["state"] for found in process._LinuxGroup(program.pid, 0).members()], ["S"])
        with patch.object(process, "_naming", return_value={program.pid: process._linux_process(program.pid)}):
            self.assertEqual(len(stop_left_behind(self.job)), 1)
        self.assertEqual(program.wait(1), -signal.SIGTERM)
        self.assertEqual(process._LinuxGroup(program.pid, 0).members(), [])
        program, runner = begin(), ProcessRunner()
        runner._register(program)
        runner._stop(program)
        self.assertEqual(program.returncode, -signal.SIGTERM)
        self.assertEqual(runner.last_termination["live_group_after"], [])

    def test_one_that_ignores_sigterm_is_killed(self):
        engine = self.start("trap '' TERM; while true; do sleep 0.2; done", self.job / "a.tsv")
        started = time.monotonic()
        self.assertEqual(len(stop_left_behind(self.job, seconds=0.5)), 1)
        self.assertEqual(engine.wait(5), -signal.SIGKILL)
        self.assertLess(time.monotonic() - started, 5)


@unittest.skipUnless(sys.platform == "linux", "Linux signals")
class StopSignalTests(unittest.TestCase):
    def test_kill_a_closed_terminal_and_ctrl_c_reach_one_handler(self):
        seen = []
        before = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        previous = on_stop_signals(lambda number, frame: seen.append(number))
        try:
            for number in before:
                os.kill(os.getpid(), number)
        finally:
            restore_signals(previous)
        self.assertEqual(seen, list(before))
        self.assertEqual({number: signal.getsignal(number) for number in before}, before)

    def test_a_script_stopped_by_kill_stops_its_engine(self):
        # an engine runs in a session of its own (ProcessRunner): `kill` ended the script alone, the engine went on
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        script = folder / "script.py"
        script.write_text("""import sys
sys.path.insert(0, sys.argv[1])
from metapool.platform.process import ProcessRunner, stoppable
def main():
    print("on", flush=True)
    ProcessRunner().run(["/bin/bash", "-c", "exec -a engine-of-the-script sleep 60"], cwd="/", stdout=sys.argv[2] + ".out",
                        stderr=sys.argv[2] + ".err")
sys.exit(stoppable(main, "Stopped; words of the script."))
""", encoding="utf-8")
        for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            with self.subTest(signal=number.name):
                child = subprocess.Popen([sys.executable, "-B", str(script), str(SOURCE), str(folder / number.name)],
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.assertEqual(child.stdout.readline(), "on\n")
                time.sleep(0.7)
                child.send_signal(number)
                said = child.communicate(timeout=30)[1]
                self.assertEqual((child.returncode, said.strip().splitlines()[-1]), (130, "Stopped; words of the script."))
                left = subprocess.run(["pgrep", "-f", "engine-of-the-script"], capture_output=True, text=True).stdout
                self.assertEqual(left, "")

    def test_nohup_stays_nohup(self):
        before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        try:
            previous = on_stop_signals(interrupt)
            self.assertNotIn(signal.SIGHUP, previous)
            os.kill(os.getpid(), signal.SIGHUP)                    # ignored
            with self.assertRaises(KeyboardInterrupt):
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(1)
            restore_signals(previous)
        finally:
            signal.signal(signal.SIGHUP, before)


class ElsewhereTests(unittest.TestCase):
    def test_nothing_is_looked_for_outside_linux(self):
        if sys.platform != "linux":
            self.assertEqual(stop_left_behind(Path(tempfile.gettempdir())), [])


if __name__ == "__main__":
    unittest.main()
