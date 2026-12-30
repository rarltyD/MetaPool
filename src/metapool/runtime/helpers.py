"""Python work in processes of its own.

What MetaPool does to a chunk of Greedy beside the search, or to the answers of one sample at the end, is Python that
reads, checks, hashes and writes small files. Threads of one interpreter do not share such work, they slow it down:
every call of the system lets the interpreter go and waits to have it again (134 chunks checked and given their
checkpoints: 9.5 ms of processor time each in one thread, 48 in eight). So the work goes to a few more interpreters,
started for it and ended with it.

The parent gives small tasks and gets small answers, pickled, through pipes that only these processes hold. It alone
decides the order and what comes next; a helper touches the files its task is about, its logs and, line by line, the
journal of the job. `Here` does the same tasks in this process, one after another: for a few of them, on Windows, and
where helpers cannot be started.

Nothing of a job may run on once the job has ended, however it ended:
- Stop, or a task that failed: `abort` tells the helpers (SIGTERM: a helper stops its own engine first), waits for them,
  kills what does not end, and then stops an engine a killed helper left;
- MetaPool killed outright: the kernel tells the helpers so (PR_SET_PDEATHSIG), and a job resumed at once stops what
  still names its folder, a helper as well as an engine (process.stop_left_behind).
"""
from __future__ import annotations

from collections import deque
from concurrent.futures import Future
import ctypes
from dataclasses import dataclass
import importlib
import os
from pathlib import Path
import pickle
import selectors
import signal
import struct
import subprocess
import sys
import threading
import time
import traceback
from typing import Callable

from metapool.engines.kaiju import registry
from metapool.platform.process import HELPER_MARK, ProcessCancelled, stop_left_behind
from .store import JobError

CODE = "import sys; sys.path.insert(0, sys.argv[2]); from metapool.runtime.helpers import serve; serve()"
START_SECONDS = 60.0  # for every helper to say that it is ready
STOP_SECONDS = 10.0   # for a helper to stop its engine and end; an engine is given 3 seconds and killed then
GIVEN = 2             # tasks a helper holds: the one it does and the next, so that it does not wait for the parent
_SIZE = struct.Struct("<Q")


@dataclass(frozen=True)
class Setup:
    """What a helper makes before its first task: `module`.`function`(context, *arguments) returns the callable that
    does the tasks. `known`: digests of pinned files the parent has read (registry.known_digests), so that a helper
    does not read a database of hundreds of GB again. `paths`: folders to import `module` from (the tests)."""
    module: str
    function: str
    arguments: tuple = ()
    known: tuple = ()
    paths: tuple = ()


class Context:
    """What a setup function is given in a helper: `cancel_event` for a ProcessRunner, `check` for everything else."""

    def __init__(self):
        self.cancel_event = threading.Event()

    def check(self) -> None:
        if self.cancel_event.is_set():
            raise ProcessCancelled("Analysis was cancelled")


def how_many(tasks: int, threads: int, *, most: int, budget_mb=None, task_mb: float = 0.0, worth: int = 8) -> int:
    """Processes for `tasks` tasks: no more than the processors the job may use, than `most`, than the memory limit
    holds at `task_mb` each, and than have `worth` tasks each to do (one takes ~0.4 s to start). 1: `Here`.
    METAPOOL_HELPERS=<n> gives the number instead (checks; 1 does everything in this process)."""
    if sys.platform != "linux":
        return 1
    forced = os.environ.get("METAPOOL_HELPERS", "").strip()
    if forced:
        if not forced.isdigit():
            raise JobError("METAPOOL_HELPERS must be a number of processes")
        return max(1, min(int(forced), tasks))
    fit = most if budget_mb is None or task_mb <= 0 else int(budget_mb // task_mb)
    return max(1, min(threads, most, fit, tasks // worth))


def python_command() -> list[str]:
    """This Python, started once more: by its launcher where it has one (the bundled Python runs with a loader and
    libraries of its own; started without them it would take the system's, and on a Linux whose own are older than
    those it was built with it does not start at all)."""
    executable = Path(sys.executable)
    launcher = executable.parent.parent / "launch-python"
    return [str(launcher)] if launcher.is_file() else [str(executable)]


def _exactly(descriptor: int, size: int) -> bytes:
    """`size` bytes of a pipe; b"" when it was closed before the first."""
    parts, left = [], size
    while left:
        block = os.read(descriptor, min(left, 1 << 20))
        if not block:
            if parts:
                raise EOFError("A message was cut short")
            return b""
        parts.append(block)
        left -= len(block)
    return b"".join(parts)


def _receive(descriptor: int):
    """The next message of a pipe; EOFError when its writer is gone. Never reads into the one after it, so a selector
    that says a pipe has something to read is right."""
    head = _exactly(descriptor, _SIZE.size)
    if not head:
        raise EOFError("The pipe was closed")
    return pickle.loads(_exactly(descriptor, _SIZE.unpack(head)[0]))


def _send(descriptor: int, message) -> None:
    data = pickle.dumps(message, protocol=pickle.HIGHEST_PROTOCOL)
    view = memoryview(_SIZE.pack(len(data)) + data)
    while view:
        view = view[os.write(descriptor, view):]


class Here:
    """The tasks done in this process, each where it is given: `work` with `check` as its last argument."""
    count = 1

    def __init__(self, work: Callable, check: Callable[[], None] = lambda: None):
        self._work, self._check = work, check

    def submit(self, *task) -> Future:
        future = Future()
        future.set_result(self._work(*task, self._check))  # its failure is raised here, as by a plain call
        return future

    def wait(self, left: int = 0) -> None:
        pass

    def close(self) -> None:
        pass

    def abort(self) -> None:
        pass


class _Helper:
    def __init__(self, command: list[str], log, told: str):
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, bufsize=0,
                                        start_new_session=True)
        self.told = told                     # where its messages are, as a person reads it
        self.given: deque[Future] = deque()  # its tasks without an answer, in the order it does them

    def send(self, message) -> None:
        try:
            _send(self.process.stdin.fileno(), message)
        except OSError:
            pass  # it is gone: what it said last, or that it is gone, is what `receive` finds

    def receive(self):
        try:
            return _receive(self.process.stdout.fileno())
        except (EOFError, OSError):
            try:
                code = self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                code = None
            raise JobError(f"A helper process of MetaPool ended unexpectedly (exit code {code}); its messages are in "
                           + self.told) from None

    def close_pipes(self) -> None:
        for stream in (self.process.stdin, self.process.stdout):
            try:
                stream.close()
            except OSError:
                pass


class Helpers:
    """`count` interpreters that do the tasks of one Setup. Used by one thread."""

    def __init__(self, count: int, setup: Setup, *, folder: Path, log: Path, check: Callable[[], None] = lambda: None):
        """`folder`: the job's own, named in the command line of each helper; `log`: where they write what goes wrong.
        Raises when one of them does not start (`start` then says Here)."""
        self.count, self.folder, self._check = count, Path(folder), check
        source = Path(registry.__file__).resolve().parents[3]
        told = f"logs/{Path(log).name} of the analysis" if Path(log).parent.name == "logs" else str(log)
        self._members: list[_Helper] = []
        self._selector = selectors.DefaultSelector()
        try:
            with Path(log).open("ab") as stream:
                for _ in range(count):
                    self._members.append(_Helper([*python_command(), "-I", "-B", "-c", CODE, HELPER_MARK, str(source),
                                                  str(self.folder) + "/"], stream, told))
            until = time.monotonic() + START_SECONDS
            for helper in self._members:
                self._selector.register(helper.process.stdout, selectors.EVENT_READ, helper)
                helper.given.append(Future())  # that it is ready is its first answer
                helper.send((os.getpid(), setup))
            while any(helper.given for helper in self._members):
                if time.monotonic() > until:
                    raise JobError("The helper processes of MetaPool did not start in time")
                self._answers()
        except BaseException:
            self.abort()
            raise

    def _answers(self) -> None:
        """Waits a moment for answers and takes those that are there; the first failure is raised."""
        self._check()
        for key, _ in self._selector.select(0.2):
            helper = key.data
            done, value = helper.receive()
            future = helper.given.popleft()
            if not done:
                raise value
            future.set_result(value)

    def submit(self, *task) -> Future:
        """Gives the task to the helper with the least to do, when one has room for it."""
        helper = min(self._members, key=lambda one: len(one.given))
        while len(helper.given) >= GIVEN:
            self._answers()
            helper = min(self._members, key=lambda one: len(one.given))
        future = Future()
        helper.given.append(future)
        helper.send(task)
        return future

    def wait(self, left: int = 0) -> None:
        """Until at most `left` tasks are without an answer."""
        while sum(len(helper.given) for helper in self._members) > left:
            self._answers()

    def close(self) -> None:
        """Ends the helpers, which have nothing left to do."""
        self.wait()
        for helper in self._members:
            helper.send(None)
        self._end(None)

    def abort(self) -> None:
        """Ends the helpers whatever they do, and returns when nothing of them runs."""
        self._end(signal.SIGTERM)

    def _end(self, sent) -> None:
        for helper in self._members:
            if sent is not None and helper.process.poll() is None:
                helper.process.send_signal(sent)
        until, ended = time.monotonic() + STOP_SECONDS, True
        for helper in self._members:
            try:
                helper.process.wait(timeout=max(0.0, until - time.monotonic()))
            except subprocess.TimeoutExpired:
                helper.process.kill()
                helper.process.wait()
            ended = ended and helper.process.returncode == 0
            helper.close_pipes()
        self._members.clear()
        self._selector.close()
        if not ended:  # killed, here or by the kernel: its engine, in a session of its own, did not hear of it
            stop_left_behind(self.folder)


def start(count: int, setup: Setup, here: Callable, *, folder: Path, log: Path,
          check: Callable[[], None] = lambda: None) -> Here | Helpers:
    """`count` helpers, or `Here` for one; also when they cannot be started (no memory, no room for more processes),
    which is written in their log: the work is then done as it was before there were any, and what is wrong with the
    job's own files is found there."""
    if count > 1:
        try:
            return Helpers(count, setup, folder=folder, log=log, check=check)
        except ProcessCancelled:
            raise
        except Exception as error:
            try:
                with Path(log).open("a", encoding="utf-8") as stream:
                    stream.write(f"{type(error).__name__}: {error}\nThe work is done in one process.\n")
            except OSError:     # the log is on the job's own disk; a lost note is no reason to stop the job
                pass
    return Here(here, check)


# --- in a helper ----------------------------------------------------------------------------------------------------


def _with_the_parent(parent: int) -> None:
    """Linux tells this process (SIGTERM) when the parent ends, however it ends."""
    ctypes.CDLL(None, use_errno=True).prctl(1, int(signal.SIGTERM), 0, 0, 0)  # PR_SET_PDEATHSIG
    if os.getppid() != parent:  # it ended before that was asked for
        raise SystemExit(0)


def _picklable(error: BaseException) -> BaseException:
    """The error itself, if it goes through a pipe as it is; else its text."""
    try:
        if type(pickle.loads(pickle.dumps(error))) is type(error):
            return error
    except Exception:
        pass
    return JobError(f"{type(error).__name__}: {error}")


def _note(text: str) -> None:
    """Into the helpers' log, which is on the job's own disk: when that is full the note is lost, and the failure still
    goes to the parent as what it is. (Python's own stream would keep what it could not write and fail again later.)"""
    try:
        os.write(2, text.encode("utf-8", "replace"))
    except OSError:
        pass


def serve() -> None:
    """A helper's whole life: the setup, then one task after another until the parent says there are no more."""
    # The pipes are moved out of the way: an engine started here inherits neither, and what Python code prints goes
    # to the log, not among the answers.
    tasks, answers = os.dup(0), os.dup(1)
    nothing = os.open(os.devnull, os.O_RDONLY)
    os.dup2(nothing, 0)
    os.close(nothing)
    os.dup2(2, 1)
    context, idle = Context(), [True]

    def stopped(signum, frame):
        context.cancel_event.set()
        if idle[0]:
            raise SystemExit(0)
    signal.signal(signal.SIGTERM, stopped)
    signal.signal(signal.SIGINT, stopped)

    def answer(work, *arguments) -> bool:
        """Does a piece of work and sends (True, its result) or (False, its error)."""
        idle[0] = False
        try:
            message = (True, work(*arguments))
        except BaseException as error:
            if not isinstance(error, ProcessCancelled):
                _note(traceback.format_exc())
            message = (False, _picklable(error))
        _send(answers, message)
        idle[0] = True
        return message[0]
    try:
        parent, setup = _receive(tasks)
        _with_the_parent(parent)
        registry.know(setup.known)
        sys.path[1:1] = setup.paths
        made = []

        def begin():
            made.append(getattr(importlib.import_module(setup.module), setup.function)(context, *setup.arguments))
        if not answer(begin):
            return
        while not context.cancel_event.is_set():
            task = _receive(tasks)
            if task is None:
                return
            answer(made[0], *task, context.check)
    except (EOFError, OSError):
        return  # the parent is gone
