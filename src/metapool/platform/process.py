from pathlib import Path
import ctypes
from dataclasses import dataclass
import os
import queue
import re
import select
import selectors
import signal
import subprocess
import sys
import threading
import time
from metapool.core.winpaths import public_path

SESSION_SAMPLE_SECONDS = 0.1  # memory sampling interval of open engine sessions
HELPER_MARK = "metapool-helper"  # an argument of every helper process (runtime/helpers.py), before its job's folder
# How long a program that was told to end, or killed, may still be there. Linux takes its memory back page by page: a mapped
# index of 100 GB is let go of in 3 to 10 seconds where its pages are single ones (measured: 23 to 86 ms per GB).
LETTING_GO_SECONDS = 120.0


class ProcessCancelled(RuntimeError):
    """The current engine process was stopped at the user's request."""


class MemoryBudgetExceeded(RuntimeError):
    """Sampled engine resident memory exceeded the requested budget."""


def _linux_process(pid: int, thread: str | None = None) -> dict | None:
    """Read identity/group fields without reaping a child or signalling a PID; with `thread`, those of a thread of it."""
    try:
        data = Path(f"/proc/{pid}/stat" if thread is None else f"/proc/{pid}/task/{thread}/stat").read_text()
        # Linux comm can contain spaces and parentheses; fields begin after
        # its last closing parenthesis. starttime is field 22 (index 19 here).
        fields = data[data.rfind(")") + 2:].split()
        return {"pid": pid, "state": fields[0], "parent": int(fields[1]),
                "group": int(fields[2]), "session": int(fields[3]),
                "starttime": int(fields[19])}
    except (OSError, ValueError, IndexError):
        return None


@dataclass
class _LinuxGroup:
    pid: int
    starttime: int
    stopped: bool = False

    def verify_owner(self) -> None:
        current = _linux_process(self.pid)
        if (current is None or current["starttime"] != self.starttime
                or current["group"] != self.pid or current["session"] != self.pid):
            raise RuntimeError("Linux engine process-group ownership changed; refusing to signal another group")

    def members(self) -> list[dict]:
        """The processes of the group. Linux calls a program ended (Z) as soon as its first thread is, though another may
        still work or give the memory back: the state said here is then that thread's."""
        result = []
        for path in Path("/proc").iterdir():
            if path.name.isdecimal():
                current = _linux_process(int(path.name))
                if current is not None and current["group"] == self.pid and current["session"] == self.pid:
                    if current["state"] in {"Z", "X"}:
                        current["state"] = _state_of_the_rest(path, current["state"])
                    result.append(current)
        return result


def _state_of_the_rest(process: Path, ended: str) -> str:
    """Linux: the state of a thread of /proc/<pid> `process` that has not ended, or `ended` when there is none."""
    try:
        threads = os.listdir(process / "task")
    except OSError:
        return ended
    states = [found["state"] for found in (_linux_process(int(process.name), thread) for thread in threads) if found]
    return next((state for state in states if state not in {"Z", "X"}), ended)


def _of_a_package(process: Path) -> bool:
    """Linux: whether /proc/<pid> `process` runs a program of one of MetaPool's packages. Each of them (engines,
    coordinators, database tools) is started by the loader kept in its package, beside the package's description."""
    try:
        loader = Path(os.readlink(process / "exe"))
    except OSError:
        return False
    return (loader.parent.name == "runtime" and loader.name.startswith("ld-linux-")
            and any((loader.parents[1] / name).is_file() for name in ("engine.json", "tools.json")))


def _naming(folders) -> dict[int, dict]:
    """Linux: {process group: one of its processes} of this account's sessions other than ours in which a program of
    MetaPool's packages, or a helper process of MetaPool itself, names a file inside one of `folders` among its
    arguments (stop_left_behind)."""
    wanted = [os.fsencode(str(Path(folder).resolve())) + b"/" for folder in folders]
    found: dict[int, dict] = {}
    for path in Path("/proc").iterdir():
        if not path.name.isdecimal():
            continue
        current = _linux_process(int(path.name))
        if (current is None or current["state"] in {"Z", "X"} or current["session"] != current["group"]
                or current["group"] == os.getpgrp()):
            continue
        try:
            if path.stat().st_uid != os.getuid():
                continue
            arguments = (path / "cmdline").read_bytes()
        except OSError:
            continue
        if any(folder in arguments for folder in wanted) and (
                _of_a_package(path) or HELPER_MARK.encode() in arguments.split(b"\0")):
            found.setdefault(current["group"], dict(current, command=arguments.replace(b"\0", b" ").decode(
                "utf-8", "replace").strip()))
    return found


def stop_left_behind(*folders: str | Path, seconds: float = 3.0) -> list[dict]:
    """Linux: stop the engines that an earlier run of this very job left running, and return them.

    An engine runs in a session of its own (ProcessRunner), so when MetaPool itself is killed outright (kill -9, the
    kernel short of memory) nobody stops its engines: they went on for hours, held their memory, and wrote into
    the files that the resumed job writes again. Only the holder of the job's lock may call this:
    whoever started them is gone. A process group is stopped when it is a session of its own, of this account, and
    a program of MetaPool's packages in it (or a helper process) names a file inside `folders`, the job's own: the
    program that shows the user a file of the job, opened by the window in a session of its own too, is nobody's engine. Raises when one does not stop."""
    if sys.platform != "linux":
        return []
    left = _naming(folders)
    # a group's number may be given to another once its last process ended: ours has a process seen in it before
    seen = {group: {(found["pid"], found["starttime"])} for group, found in left.items()}

    def living() -> list[int]:
        groups = []
        for group, known in seen.items():
            members = [member for member in _LinuxGroup(group, 0).members() if member["state"] not in {"Z", "X"}]
            births = {(member["pid"], member["starttime"]) for member in members}
            if not known.isdisjoint(births):
                known |= births
                groups.append(group)
        return groups
    for sent, patience in ((signal.SIGTERM, seconds), (signal.SIGKILL, LETTING_GO_SECONDS)):
        for group in living():
            try:
                os.killpg(group, sent)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + patience
        while living() and time.monotonic() < deadline:
            time.sleep(0.05)
    if living():
        raise RuntimeError("Programs of an earlier run of this job are still running and do not stop (process groups "
                           + ", ".join(map(str, living())) + "): restart Linux, then continue the job")
    return list(left.values())


def on_stop_signals(handler) -> dict:
    """Ctrl+C, `kill` (SIGTERM) and a terminal that closed (SIGHUP) all go to `handler`: the two last ended
    a command line at once, and its engines, in sessions of their own, went on. A SIGHUP that is ignored (nohup)
    stays ignored. Returns the handlers before: {signal number: handler}, for restore_signals."""
    previous = {}
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        number = getattr(signal, name, None)
        if number is None or (name == "SIGHUP" and signal.getsignal(number) == signal.SIG_IGN):
            continue
        previous[number] = signal.signal(number, handler)
    return previous


def restore_signals(previous: dict) -> None:
    for number, handler in previous.items():
        signal.signal(number, handler if handler is not None else signal.SIG_DFL)


def interrupt(signum, frame) -> None:
    """A handler for on_stop_signals: every one of them ends a program as Ctrl+C does."""
    raise KeyboardInterrupt


OPEN_FILES = 8192


def more_open_files() -> None:
    """Lets this program and what it starts hold OPEN_FILES files at once, if the system allows it. A database of 256
    parts has 1,536 files of packed proteins; the usual limit is 1,024 (WSL's own is 10,240), and any program may
    raise it as far as the system's hard one."""
    try:
        import resource
    except ImportError:                     # Windows has no such limit
        return
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = OPEN_FILES if hard == resource.RLIM_INFINITY else min(OPEN_FILES, hard)
    if soft != resource.RLIM_INFINITY and soft < wanted:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
        except (OSError, ValueError):       # a container may forbid it: the usual limit does for most databases
            pass


def stoppable(main, message: str) -> int:
    """The exit code of a script's main(): stopped by Ctrl+C, `kill` or a terminal that closed, it unwinds (the
    engines it runs, in sessions of their own, end with it), says `message` and gives 130."""
    more_open_files()
    previous = on_stop_signals(interrupt)
    try:
        return main() or 0
    except KeyboardInterrupt:
        try:
            print(message, file=sys.stderr, flush=True)
        except OSError:  # the terminal is gone
            pass
        return 130
    finally:
        restore_signals(previous)


def _private_mb(status_text: str) -> float | None:
    """Linux: the memory of a process the kernel cannot take back without swapping,
    RssAnon + RssShmem. VmRSS also counts RssFile: pages of mapped files
    (program text; the packed proteins mpmem and mpgreedy map read-only), which
    are page cache the kernel reclaims under pressure. Counting those made a
    coordinator that read much of a large protein pack look like it used that much
    memory. Kaiju's own reader (MEM v2, frontier v5 and older) copies its index into
    its own memory, so all of it is counted; the in-place builds (MEM v3,
    frontier v6) map the index file read-only, and those pages are page cache too,
    so the limit sees the search's own memory only. The planner still reserves each
    part's index (jobs._memory_need). Kernels without RssAnon (before 4.5) fall back
    to VmRSS."""
    values = {}
    for line in status_text.splitlines():
        key, _, rest = line.partition(":")
        if key in ("VmRSS", "RssAnon", "RssShmem"):
            values[key] = int(rest.split()[0])
    if "RssAnon" in values:
        return (values["RssAnon"] + values.get("RssShmem", 0)) / 1024
    return values["VmRSS"] / 1024 if "VmRSS" in values else None


def resident_mb(process: subprocess.Popen) -> float | None:
    """The engine's memory as the limit counts it (Windows: working set; Linux:
    _private_mb); this is not a total-job memory claim."""
    if os.name == "nt":
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t)]

        counters = Counters()
        counters.cb = ctypes.sizeof(counters)
        get_info = ctypes.WinDLL("psapi", use_last_error=True).GetProcessMemoryInfo
        get_info.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
        get_info.restype = wintypes.BOOL
        if get_info(wintypes.HANDLE(int(process._handle)), ctypes.byref(counters), counters.cb):
            return counters.WorkingSetSize / (1024 * 1024)
        return None
    try:
        return _private_mb(Path(f"/proc/{process.pid}/status").read_text())
    except (OSError, ValueError, IndexError):
        pass
    return None


def groups_resident_mb(pids) -> dict[int, float]:
    """Linux: group_resident_mb of several private groups in one pass over /proc; a group
    none of whose processes could be read is absent."""
    wanted = set(pids)
    totals: dict[int, float] = {}
    if not wanted:
        return totals
    for path in Path("/proc").iterdir():
        if not path.name.isdecimal():
            continue
        current = _linux_process(int(path.name))
        if current is None or current["group"] not in wanted or current["session"] != current["group"]:
            continue
        try:
            memory = _private_mb((path / "status").read_text())
        except (OSError, ValueError, IndexError):
            memory = None
        if memory is not None:
            totals[current["group"]] = totals.get(current["group"], 0.0) + memory
    return totals


def group_resident_mb(pid: int) -> float | None:
    """Linux: memory (_private_mb) of every process in the private group of `pid`
    (a coordinator and the engine workers it started)."""
    return groups_resident_mb((pid,)).get(pid)


def engine_path(path: str | Path, platform: str) -> str:
    absolute = str(public_path(Path(path).resolve()))
    if platform == "windows-cygwin":
        match = re.fullmatch(r"([A-Za-z]):[\\/](.*)", absolute)
        if not match:
            raise ValueError("Cygwin prototype requires a local Windows drive path")
        return f"/cygdrive/{match[1].lower()}/{match[2].replace(chr(92), '/')}"
    return absolute


class ProcessRunner:
    """Runs engine processes; several may run at once from different threads
    (MEM parts in parallel). The memory limit then applies to the sum
    of their resident memory, and per-run statistics are kept per thread."""

    def __init__(self, *, cancel_event: threading.Event | None = None,
                 memory_limit_mb: int | None = None):
        self._local = threading.local()
        self.cancel_event = cancel_event or threading.Event()
        self.memory_limit_mb = memory_limit_mb
        # The largest sum the limit compared so far, over all threads (the job's peak;
        # last_peak_rss_mb is one process's own).
        self.peak_total_mb = None
        self.last_peak_rss_mb = None
        self.last_elapsed_seconds = 0.0
        self._process = None
        self._process_lock = threading.Lock()
        self._stop_lock = threading.RLock()
        self._groups = {}
        self._sessions = set()
        self._live: dict = {}  # running process -> last sampled RSS (MiB)
        # one pass over /proc per SESSION_SAMPLE_SECONDS for every group measured
        # (when, the group ids it measured, their MiB). Every open session asks for every
        # session's group, and a sample reads all of /proc: each on its own, K replay
        # sessions would make K x K passes a tenth of a second, all under the GIL.
        self._sample_lock = threading.Lock()
        self._group_sample: tuple[float, frozenset, dict] | None = None
        self.last_termination = None

    # Statistics of the calling thread's last run (each worker thread its own).
    last_peak_rss_mb = property(lambda self: getattr(self._local, "peak", None),
                                lambda self, value: setattr(self._local, "peak", value))
    last_termination = property(lambda self: getattr(self._local, "termination", None),
                                lambda self, value: setattr(self._local, "termination", value))
    last_elapsed_seconds = property(lambda self: getattr(self._local, "elapsed", 0.0),
                                    lambda self, value: setattr(self._local, "elapsed", value))

    def _register(self, process: subprocess.Popen) -> None:
        if sys.platform == "linux":
            identity = _linux_process(process.pid)
            if identity is None or identity["group"] != process.pid or identity["session"] != process.pid:
                raise RuntimeError("Cannot verify the spawned Linux engine's private session")
            self._groups[process] = _LinuxGroup(process.pid, identity["starttime"])
        with self._process_lock:
            self._process = process
            self._live[process] = 0.0

    def _release(self, process: subprocess.Popen) -> None:
        with self._process_lock:
            if self._process is process:
                self._process = None
            self._live.pop(process, None)
        with self._stop_lock:
            self._groups.pop(process, None)

    def _exited(self, process: subprocess.Popen) -> bool:
        if sys.platform != "linux":
            return process.poll() is not None
        # WNOWAIT retains an exited group leader as a zombie until cleanup.
        # Its PID cannot be reused while /proc starttime remains our identity
        # anchor. Popen.poll/communicate must not reap it before group cleanup.
        with self._stop_lock:
            if process.returncode is not None:
                return True
            status = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            return status is not None and status.si_pid == process.pid

    @staticmethod
    def _stop_single(process: subprocess.Popen) -> None:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=LETTING_GO_SECONDS)

    def _stop(self, process: subprocess.Popen) -> None:
        # cancel(), polling and finally may all request cleanup at once.
        # Serialize the whole TERM/wait/KILL sequence, not just PID lookup.
        with self._stop_lock:
            group = self._groups.get(process)
            if sys.platform != "linux" or group is None:
                self._stop_single(process)
                return
            if group.stopped:
                return
            group.verify_owner()
            fact = {"platform": "linux", "scope": "spawned engine process group",
                    "pid": group.pid, "group": group.pid, "session": group.pid,
                    "leader_starttime_ticks": group.starttime, "term_sent": False,
                    "kill_sent": False, "native_stop_confirmed": False,
                    "tracked_pids": [], "live_group_after": None,
                    "memory_scope": "engine parent RSS only; not total job or WSL VM"}
            tracked = set()

            def living():
                members = group.members()
                tracked.update(member["pid"] for member in members)
                return [member for member in members if member["state"] not in {"Z", "X"}]

            def send(sig):
                # The unreaped leader must still have the same /proc birth,
                # group and session immediately before each group signal.
                group.verify_owner()
                try:
                    os.killpg(group.pid, sig)
                except ProcessLookupError:
                    pass

            def wait_group(seconds):
                deadline = time.monotonic() + seconds
                while living():
                    if time.monotonic() >= deadline:
                        return False
                    time.sleep(0.05)
                return True

            self.last_termination = fact
            if living():
                send(signal.SIGTERM)
                fact["term_sent"] = True
                if not wait_group(3):
                    send(signal.SIGKILL)
                    fact["kill_sent"] = True
                    if not wait_group(LETTING_GO_SECONDS):
                        fact["tracked_pids"] = sorted(tracked)
                        fact["live_group_after"] = [member["pid"] for member in living()]
                        raise RuntimeError("Linux engine group did not stop after SIGKILL")
            # Reap exactly our Popen child, never waitpid(-1) or an unrelated
            # worker. Adopted descendant zombies belong to the OS init/reaper.
            process.wait(timeout=LETTING_GO_SECONDS)
            group.stopped = True
            fact.update(tracked_pids=sorted(tracked), live_group_after=[],
                        native_stop_confirmed=True, parent_returncode=process.returncode,
                        descendant_zombie_reaping="OS init; only the direct engine parent is reaped here")

    def cancel(self) -> None:
        self.cancel_event.set()
        with self._process_lock:
            processes = list(self._live)
            sessions = list(self._sessions)
        for process in processes:
            self._stop(process)
        for session in sessions:
            self._stop(session)

    def stop_running(self) -> None:
        """Stop every engine process now running, sessions included, without marking the job
        cancelled (one parallel part failed; its siblings must not keep running). Greedy by levels replays in several sessions at once."""
        with self._process_lock:
            processes = [*self._live, *self._sessions]
        for process in processes:
            try:
                self._stop(process)
            except Exception:
                pass  # the first failure is what the caller reports

    def _memory_total(self, process: subprocess.Popen, memory: float) -> tuple[float, int]:
        """Record this process's RSS; return the sum over all running engines and their number."""
        with self._process_lock:
            if process in self._live:
                self._live[process] = memory
            return sum(self._live.values()), len(self._live)

    def open_session(self, argv: list[str], *, cwd: str | Path, stderr: str | Path,
                     ready: bytes, timeout: float | None = None, group_memory: bool = False,
                     close_seconds: float = LETTING_GO_SECONDS) -> "EngineSession":
        """Start a long-lived engine answering line requests on stdin/stdout.

        group_memory: the session starts its own workers; the memory budget then
        counts its whole private process group (Linux), not only the session.
        close_seconds: how long its clean exit after EOF may take (an index it maps is let go of first).
        """
        return EngineSession(self, argv, cwd=cwd, stderr=stderr, ready=ready, timeout=timeout,
                             group_memory=group_memory, close_seconds=close_seconds)

    def record_session(self, record: dict) -> None:
        """Hook for command journals; called once when a session closes."""

    def _groups_mb(self, pids) -> dict[int, float]:
        """Memory of these private process groups (Linux) from one pass over /proc that every
        thread shares for SESSION_SAMPLE_SECONDS; the pass measures every group the runner
        has open, so the other threads' samples find theirs in it."""
        pids = set(pids)
        if not pids or sys.platform != "linux":
            return {}
        with self._sample_lock:
            now = time.monotonic()
            sample = self._group_sample
            if sample is None or now - sample[0] >= SESSION_SAMPLE_SECONDS or not pids <= sample[1]:
                with self._process_lock:
                    measured = pids | {process.pid for process in [*self._sessions, *self._live]
                                       if getattr(process, "metapool_group_memory", False)}
                sample = self._group_sample = (now, frozenset(measured), groups_resident_mb(measured))
                # every running engine's figure in the sum follows the pass, not only the caller's
                # (else one fresh figure would stand beside the others' older ones)
                with self._process_lock:
                    for process in self._live:
                        if getattr(process, "metapool_group_memory", False) and process.pid in sample[2]:
                            self._live[process] = sample[2][process.pid]
            return {pid: sample[2][pid] for pid in pids if pid in sample[2]}

    def _note_total(self, total: float) -> None:
        """The largest sum seen (resources.json); threads sample at once."""
        with self._process_lock:
            self.peak_total_mb = max(self.peak_total_mb or 0, total)

    def _sessions_rss_mb(self) -> float | None:
        with self._process_lock:
            sessions = list(self._sessions)
        grouped = sys.platform == "linux"
        groups = self._groups_mb(process.pid for process in sessions
                                 if grouped and getattr(process, "metapool_group_memory", False))
        values = [groups.get(process.pid) if grouped and getattr(process, "metapool_group_memory", False)
                  else resident_mb(process) for process in sessions]
        values = [value for value in values if value is not None]
        return sum(values) if values else None

    def run(self, argv: list[str], *, cwd: str | Path,
            stdout: str | Path, stderr: str | Path, timeout: float | None = None,
            group_memory: bool = False) -> None:
        """group_memory: count the whole private process group (a pipeline such as
        ``mpgreedy feed | kaiju-frontier | mpgreedy fold``), not only its first process."""
        # No shell: spaces, Cyrillic text and punctuation remain single args.
        if self.cancel_event.is_set():
            raise ProcessCancelled("Analysis was cancelled")
        started = time.monotonic()
        self.last_peak_rss_mb = None
        self.last_termination = None
        with Path(stdout).open("wb") as out, Path(stderr).open("wb") as err:
            kwargs = ({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else
                      {"start_new_session": True} if sys.platform == "linux" else {})
            process = subprocess.Popen(argv, cwd=cwd, stdout=out, stderr=err,
                                       shell=False, **kwargs)
            process.metapool_group_memory = group_memory  # measured in the shared pass (_groups_mb)
            exit_fd = None
            try:
                self._register(process)
                exit_fd = _exit_descriptor(process)
                if exit_fd is not None:         # poll, not select: a descriptor may be above 1,023
                    exited = select.poll()
                    exited.register(exit_fd, select.POLLIN)
                while not self._exited(process):
                    if self.cancel_event.is_set():
                        self._stop(process)
                        raise ProcessCancelled("Analysis was cancelled")
                    memory = (self._groups_mb((process.pid,)).get(process.pid)
                              if group_memory and sys.platform == "linux" else resident_mb(process))
                    if memory is not None:
                        self.last_peak_rss_mb = max(self.last_peak_rss_mb or 0, memory)
                        total, running = self._memory_total(process, memory)
                        sessions = self._sessions_rss_mb()  # one limit for everything open
                        if sessions is not None:
                            total, running = total + sessions, running + len(self._sessions)
                        self._note_total(total)
                        if self.memory_limit_mb is not None and total > self.memory_limit_mb:
                            self._stop(process)
                            if running > 1:
                                raise MemoryBudgetExceeded(
                                    f"{running} engine processes together use {total:.1f} MiB, "
                                    f"over the {self.memory_limit_mb} MiB budget")
                            raise MemoryBudgetExceeded(
                                f"Engine resident memory {memory:.1f} MiB exceeds "
                                f"the {self.memory_limit_mb} MiB budget")
                    if timeout is not None and time.monotonic() - started > timeout:
                        self._stop(process)
                        raise subprocess.TimeoutExpired(argv, timeout)
                    if sys.platform == "linux":
                        # Wake as soon as the engine exits (a pidfd does not
                        # reap it); otherwise re-check cancel/RSS/timeout.
                        if exit_fd is None:
                            time.sleep(0.1)
                        else:
                            exited.poll(100)
                    else:
                        try:
                            process.wait(timeout=0.1)
                        except subprocess.TimeoutExpired:
                            pass
                self._stop(process)
                if self.cancel_event.is_set():
                    raise ProcessCancelled("Analysis was cancelled")
                if process.returncode:
                    raise subprocess.CalledProcessError(process.returncode, argv)
            finally:
                self.last_elapsed_seconds = time.monotonic() - started
                if exit_fd is not None:
                    os.close(exit_fd)
                try:
                    self._stop(process)
                finally:
                    self._release(process)

    def _capture_linux(self, argv: list[str], cwd: str | Path) -> subprocess.CompletedProcess:
        process = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   shell=False, start_new_session=True)
        selector = selectors.DefaultSelector()
        output = {"stdout": bytearray(), "stderr": bytearray()}
        started = time.monotonic()
        self.last_termination = None
        try:
            self._register(process)
            for name, stream in (("stdout", process.stdout), ("stderr", process.stderr)):
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ, name)
            while selector.get_map() or not self._exited(process):
                if self.cancel_event.is_set():
                    self._stop(process)
                    raise ProcessCancelled("Analysis was cancelled")
                if time.monotonic() - started > 30:
                    self._stop(process)
                    raise subprocess.TimeoutExpired(argv, 30)
                if self._exited(process):
                    self._stop(process)
                if not selector.get_map():
                    time.sleep(0.05)
                    continue
                for key, _ in selector.select(timeout=0.1):
                    try:
                        data = os.read(key.fileobj.fileno(), 65536)
                    except BlockingIOError:
                        continue
                    if data:
                        output[key.data].extend(data)
                    else:
                        selector.unregister(key.fileobj)
            if self.cancel_event.is_set():
                raise ProcessCancelled("Analysis was cancelled")
            self._stop(process)
            decode = lambda value: value.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
            return subprocess.CompletedProcess(argv, process.returncode,
                                               decode(output["stdout"]), decode(output["stderr"]))
        finally:
            selector.close()
            try:
                self._stop(process)
            finally:
                self._release(process)
                process.stdout.close()
                process.stderr.close()

    def capture(self, argv: list[str], *, cwd: str | Path) -> subprocess.CompletedProcess:
        if self.cancel_event.is_set():
            raise ProcessCancelled("Analysis was cancelled")
        if sys.platform == "linux":
            return self._capture_linux(argv, cwd)
        kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        process = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, encoding="utf-8", errors="replace", shell=False, **kwargs)
        self._register(process)
        started = time.monotonic()
        try:
            while True:
                if self.cancel_event.is_set():
                    self._stop(process)
                    raise ProcessCancelled("Analysis was cancelled")
                if time.monotonic() - started > 30:
                    self._stop(process)
                    raise subprocess.TimeoutExpired(argv, 30)
                try:
                    stdout, stderr = process.communicate(timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    pass
            if self.cancel_event.is_set():
                raise ProcessCancelled("Analysis was cancelled")
            return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
        finally:
            try:
                self._stop(process)
            finally:
                self._release(process)


def _exit_descriptor(process: subprocess.Popen) -> int | None:
    """Linux pidfd that becomes readable when the child exits, without reaping."""
    opener = getattr(os, "pidfd_open", None)
    if sys.platform != "linux" or opener is None:
        return None
    try:
        return opener(process.pid)
    except OSError:
        return None


class SessionProtocolError(RuntimeError):
    """A session engine answered outside its line protocol or limits."""


class EngineSession:
    """One long-lived engine process with line requests and framed answers.

    The caller sends one request line and copies answer lines up to an exact
    terminator line. While waiting, cancellation, sampled RSS (the SUM over all
    open sessions of this runner) and the timeout are checked, as in
    ProcessRunner.run. The process has its own Linux session/group and is
    stopped through the same owner checks. An early exit, extra output or a
    limit breach is an error; nothing is retried, skipped or truncated.
    """

    def __init__(self, runner: ProcessRunner, argv: list[str], *, cwd: str | Path,
                 stderr: str | Path, ready: bytes, timeout: float | None, group_memory: bool = False,
                 close_seconds: float = LETTING_GO_SECONDS):
        if runner.cancel_event.is_set():
            raise ProcessCancelled("Analysis was cancelled")
        self.runner, self.argv, self.cwd, self.stderr_path = runner, list(argv), str(cwd), str(stderr)
        self.timeout = timeout
        self.close_seconds = close_seconds
        self.started = self._waiting_since = time.monotonic()
        self.requests = 0
        self.peak_rss_mb = None
        self.load_seconds = None
        self.closed = False
        self._sampled_at = float("-inf")
        self._buffer = b""   # unread engine output from _pos on; b"" when all of it was read
        self._pos = 0
        self.pending = 0      # requests sent whose answers were not read yet (pipelining)
        self._chunks = queue.Queue()
        self._stderr = Path(stderr).open("wb")
        kwargs = ({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else
                  {"start_new_session": True} if sys.platform == "linux" else {})
        try:
            self.process = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=self._stderr, shell=False, bufsize=0, **kwargs)
        except BaseException:
            self._stderr.close()
            raise
        self.process.metapool_group_memory = group_memory
        try:
            if sys.platform == "linux":
                identity = _linux_process(self.process.pid)
                if (identity is None or identity["group"] != self.process.pid
                        or identity["session"] != self.process.pid):
                    raise RuntimeError("Cannot verify the spawned Linux engine's private session")
                with runner._stop_lock:
                    runner._groups[self.process] = _LinuxGroup(self.process.pid, identity["starttime"])
            with runner._process_lock:
                runner._sessions.add(self.process)
            self._reader = threading.Thread(target=self._read, daemon=True)
            self._reader.start()
            if self._next_line(1024) != ready:
                raise SessionProtocolError("Session engine did not report readiness" + self._stderr_tail())
            self.load_seconds = time.monotonic() - self.started
        except BaseException as error:
            self._finish(error)
            raise

    def _read(self):
        stream = self.process.stdout
        while True:
            try:
                data = os.read(stream.fileno(), 65536)
            except OSError:
                data = b""
            self._chunks.put(data)
            if not data:
                return

    def _wait(self) -> bytes:
        try:
            data = self._chunks.get(timeout=0.1)
        except queue.Empty:
            data = None
        runner = self.runner
        if runner.cancel_event.is_set():
            raise ProcessCancelled("Analysis was cancelled")
        # /proc is sampled at most every SESSION_SAMPLE_SECONDS, not per answer
        # chunk: short Greedy answers arrive thousands of times per second.
        memory, now = None, time.monotonic()
        if now - self._sampled_at >= SESSION_SAMPLE_SECONDS:
            self._sampled_at = now
            memory = runner._sessions_rss_mb()
            if memory is not None:  # plus engines started by run() meanwhile
                with runner._process_lock:
                    memory += sum(runner._live.values())
        if memory is not None:
            self.peak_rss_mb = max(self.peak_rss_mb or 0, memory)
            runner._note_total(memory)
            if runner.memory_limit_mb is not None and memory > runner.memory_limit_mb:
                raise MemoryBudgetExceeded(f"Open engine sessions use {memory:.1f} MiB, "
                                           f"over the {runner.memory_limit_mb} MiB budget")
        if self.timeout is not None and time.monotonic() - self._waiting_since > self.timeout:
            raise subprocess.TimeoutExpired(self.argv, self.timeout)
        if data == b"":
            self._chunks.put(b"")  # keep EOF visible to close()
            raise SessionProtocolError("Session engine closed its output before a complete answer" + self._stderr_tail())
        return data or b""

    def _next_line(self, max_line: int) -> bytes:
        self._waiting_since = time.monotonic()
        while True:
            # A read position instead of slicing the rest of the buffer per line:
            # pipelined answers can put thousands of short lines in one chunk.
            end = self._buffer.find(b"\n", self._pos)
            if end >= 0:
                if end + 1 - self._pos > max_line:
                    raise SessionProtocolError("Session engine line exceeds its explicit limit")
                line, self._pos = self._buffer[self._pos:end + 1], end + 1
                if self._pos == len(self._buffer):
                    self._buffer, self._pos = b"", 0
                return line
            if len(self._buffer) - self._pos > max_line:
                raise SessionProtocolError("Session engine line exceeds its explicit limit")
            self._buffer, self._pos = self._buffer[self._pos:] + self._wait(), 0

    def exchange(self, request: bytes, terminator: bytes, sink, *, max_bytes: int, max_line: int) -> int:
        """Send one request line; copy every answer line through the terminator."""
        if self.pending:
            raise SessionProtocolError("Pipelined session requests still await their answers")
        self.send(request)
        return self.receive(terminator, sink, max_bytes=max_bytes, max_line=max_line)

    def send(self, request: bytes) -> None:
        """Pipelining: send one request line now, read its answer later with receive().

        The engine answers requests in order; the reader thread keeps draining its
        output, so any number of requests may be in flight without a deadlock.
        """
        self.send_many([request])

    def send_many(self, requests: list[bytes]) -> None:
        """Several pipelined request lines in one write."""
        if self.closed:
            raise SessionProtocolError("Session is already closed")
        if (any(not request.endswith(b"\n") or request.count(b"\n") != 1 for request in requests)
                or (not self.pending and self._buffer)):
            raise SessionProtocolError("Session request must be exactly one line")
        try:
            data = memoryview(b"".join(requests))
            while data:  # a raw pipe write may take only part of a large batch
                data = data[self.process.stdin.write(data):]
            self.process.stdin.flush()
        except OSError as error:
            self._check_stop()
            raise SessionProtocolError(f"Session engine stopped accepting requests: {error}") from error
        self.pending += len(requests)

    def receive(self, terminator: bytes, sink, *, max_bytes: int, max_line: int) -> int:
        """Copy the answer of the oldest unanswered request through its terminator."""
        if self.closed:
            raise SessionProtocolError("Session is already closed")
        if not self.pending:
            raise SessionProtocolError("No session request awaits an answer")
        total = 0
        while True:
            line = self._next_line(max_line)
            total += len(line)
            if total > max_bytes:
                raise SessionProtocolError("Session answer exceeds its explicit byte limit; no truncation")
            sink.write(line)
            if line == terminator:
                break
        self.pending -= 1
        if not self.pending and self._buffer:
            raise SessionProtocolError("Session engine wrote data after its completion row")
        self.requests += 1
        return total

    def _finish(self, error):
        if self.closed:
            return
        self.closed = True
        runner, process = self.runner, self.process
        try:
            runner._stop(process)
        finally:
            with runner._process_lock:
                runner._sessions.discard(process)
            with runner._stop_lock:
                runner._groups.pop(process, None)
            for stream in (process.stdin, process.stdout):
                try:
                    stream.close()
                except OSError:
                    pass
            self._stderr.close()
            runner.record_session({
                "argv": self.argv, "cwd": self.cwd, "stdout": "session pipe", "stderr": self.stderr_path,
                "started_unix": round(time.time() - (time.monotonic() - self.started), 3),
                "elapsed_seconds": time.monotonic() - self.started, "session": True,
                "load_seconds": self.load_seconds, "requests": self.requests,
                "sampled_engine_peak_rss_mb": self.peak_rss_mb, "returncode": process.returncode,
                "termination": runner.last_termination,
                "error": None if error is None else f"{type(error).__name__}: {error}"})

    def _stderr_tail(self) -> str:
        """The engine's own last words (e.g. its limit refusal), not only "closed"."""
        try:
            with open(self.stderr_path, "rb") as stream:
                stream.seek(max(0, os.path.getsize(self.stderr_path) - 2000))
                lines = [line.strip() for line in stream.read().decode("utf-8", "replace").splitlines() if line.strip()]
        except OSError:
            return ""
        return (": " + " | ".join(lines[-3:])) if lines else ""

    def _check_stop(self) -> None:
        """A stop of the job ends the engine by a signal, whatever it does just then: that is no failure of the engine's."""
        if self.runner.cancel_event.is_set():
            raise ProcessCancelled("Analysis was cancelled")

    def close(self) -> None:
        """End of requests: EOF on stdin; the engine must then exit 0 by itself."""
        if self.closed:
            return
        error = None
        try:
            try:
                self.process.stdin.close()
            except OSError:
                pass
            deadline = time.monotonic() + self.close_seconds
            while True:
                self._check_stop()
                if self._buffer:
                    raise SessionProtocolError("Session engine wrote data after its last request")
                try:
                    data = self._chunks.get(timeout=0.1)
                except queue.Empty:
                    if time.monotonic() > deadline:
                        self._check_stop()
                        raise subprocess.TimeoutExpired(self.argv, self.close_seconds)
                    continue
                if data:
                    raise SessionProtocolError("Session engine wrote data after its last request")
                break
            while not self.runner._exited(process := self.process):
                self._check_stop()
                if time.monotonic() > deadline:
                    raise subprocess.TimeoutExpired(self.argv, self.close_seconds)
                time.sleep(0.01)
            self.runner._stop(process)
            self._check_stop()
            if process.returncode:
                raise subprocess.CalledProcessError(process.returncode, self.argv)
        except BaseException as caught:
            error = caught
            raise
        finally:
            self._finish(error)

    def abort(self, error: BaseException | None = None) -> None:
        """Stop the engine group now (used on any caller-side failure)."""
        self._finish(error or RuntimeError("Session aborted by its caller"))
