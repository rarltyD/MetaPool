"""The next database part read into memory while a part is searched.

An engine reads its part's index whole before it searches: Kaiju reads the .fmi into its own memory. With one part
in memory at a time, the next part's file would be read only once the search before it had ended, and the index of a
part can have 87 GiB: minutes of disk for each. So while part N is searched, part N+1's file is read once
into the page cache, and its engine then loads it from memory.

The kernel's hint for this is not enough. posix_fadvise(WILLNEED) reads no more than the disk's read-ahead
window (`read_ahead_kb`: 8 MiB on WSL's disks), so it brings in 8 MiB of each part. Here the file is read with read(), by the rules of frontier v5's --prefetch:
- not before part N's engine has loaded its index (Kaiju's verbose line «HH:MM:SS Start classification using N
  threads.», written to its log once the index is in memory), so the two reads never share the disk;
- then part N's own file pages are dropped: the engine holds its copy, and those pages would push the next part
  out of the page cache;
- part N+1 is read only into free memory: MemFree must hold the file and 1 GiB more, and 1 GiB must stay free
  while it is read (asked again every 128 MiB). What it reads is clean page cache, read once: the first memory the
  kernel takes back when a program asks for more;
- the read stops once part N+1 has started (its engine reads it then) or the pass has ended.

A pass's last part keeps its pages. It is a hint only: whatever fails leaves the file unread, the job runs as it
would without it, and the answers never depend on it. What was done goes to a file the job names, one line per part
(MEM: the run's logs/mem2-read-ahead.jsonl).

An engine that reads its index in place (MEM v3, frontier v6: the .fmi mapped, engines/kaiju/adapter
.index_in_place) holds no copy. Its part's pages in the page cache are its index, so they are never dropped while
it searches. A part's pages are dropped once its search has ended instead, when the database does not fit in
memory (fits_in_memory): then the next part is read into the memory the finished one held. A database that fits
keeps them all, for the next pass or job. An engine's mapping can outlive the engine by a moment, and DONTNEED
drops no mapped page: a release drops again while the part's pages stay (drop_released).
"""
from __future__ import annotations

import ctypes
import json
import mmap
import os
from pathlib import Path
import re
import stat
import sys
import threading
import time
from typing import Callable

# kaiju.cpp with -v (core/models.KaijuProfile.arguments) writes this line once the index is loaded and the input
# files are open; getCurrentTime() is HH:MM:SS (util.cpp). The whole line, from its start: the lines before it
# name the input, output, taxonomy and index files. kaiju -Q (pass 2 of the two MEM passes) writes
# no such line.
LOADED = re.compile(rb"(?m)^[0-9]{2}:[0-9]{2}:[0-9]{2} Start classification using [1-9][0-9]* threads\.\r?\n")
SPARE_BYTES = 1 << 30  # free memory left beside the read part, at its start and while it is read
BLOCK_BYTES = 8 << 20
RECHECK_BLOCKS = 16  # the free memory asked again every 128 MiB read
POLL_SECONDS = 0.25
LOG_HEAD_BYTES = 1 << 16
JOIN_SECONDS = 10.0
MEMINFO = "/proc/meminfo"
# a released part (drop_released): gone once no more than this share of its sampled pages stays cached; the
# drop given again after 5 ms, 10 ms, 20 ms, ... (at most 0.25 s apart) while more stays, for at most 3 s
GONE_SHARE = 0.01
SETTLE_SECONDS = 3.0
SETTLE_FIRST_SECONDS = 0.005
SETTLE_MAX_STEP_SECONDS = 0.25
SAMPLE_WINDOWS, SAMPLE_PAGES = 64, 64  # resident_share looks at no more than 4,096 pages of a file


def _meminfo(field: bytes) -> int | None:
    try:
        with open(MEMINFO, "rb") as stream:
            for line in stream:
                if line.startswith(field):
                    fields = line.split()
                    return int(fields[1]) * 1024 if len(fields) == 3 and fields[2] == b"kB" else None
    except (OSError, ValueError):
        return None
    return None


def free_memory() -> int | None:
    """MemFree of /proc/meminfo in bytes; None where it cannot be read (not Linux, or no such line)."""
    return _meminfo(b"MemFree:")


def total_memory() -> int | None:
    """MemTotal of /proc/meminfo in bytes; None where it cannot be read."""
    return _meminfo(b"MemTotal:")


def fits_in_memory(paths, total: Callable[[], int | None] | None = None) -> bool:
    """The files and SPARE_BYTES fit in the memory (MemTotal): the page cache can hold every part at once, and
    a finished part's pages are kept. True where the memory or a size cannot be read: nothing dropped."""
    memory = (total or total_memory)()
    if memory is None:
        return True
    try:
        size = sum(os.stat(path).st_size for path in paths)
    except OSError:
        return True
    return size + SPARE_BYTES <= memory


def _open(path) -> int:
    # O_NONBLOCK: a FIFO in a part's place opens without waiting for a writer, and is then refused as no regular
    # file. A regular file's reads block as usual (set_blocking below).
    return os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
                   | getattr(os, "O_BINARY", 0))


def drop_pages(path) -> bool:
    """Drop the file's clean pages from the page cache: a hint (False where it cannot be given)."""
    if not hasattr(os, "posix_fadvise"):
        return False
    try:
        descriptor = _open(path)
    except OSError:
        return False
    try:
        os.posix_fadvise(descriptor, 0, 0, os.POSIX_FADV_DONTNEED)
        return True
    except OSError:
        return False
    finally:
        os.close(descriptor)


_LIBC = None


def _libc():
    global _LIBC
    if _LIBC is None:  # two threads may both load it: the same library
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        libc.mmap.restype = ctypes.c_void_p
        libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                              ctypes.c_long]
        libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        libc.mincore.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
        _LIBC = libc
    return _LIBC


def sample_windows(pages: int) -> list[tuple[int, int]]:
    """(first page, pages) of the windows resident_share looks at in a file of `pages` pages: the whole file when
    it has no more than SAMPLE_WINDOWS * SAMPLE_PAGES pages, else SAMPLE_WINDOWS windows of SAMPLE_PAGES pages
    spread evenly from its first page to its last."""
    if pages <= 0:
        return []
    if pages <= SAMPLE_WINDOWS * SAMPLE_PAGES:
        return [(0, pages)]
    span = pages - SAMPLE_PAGES
    return [(index * span // (SAMPLE_WINDOWS - 1), SAMPLE_PAGES) for index in range(SAMPLE_WINDOWS)]


def resident_share(path) -> float | None:
    """The share of a file's pages in the page cache, from the pages of sample_windows: mincore() on a
    read-only shared mapping that is never touched, so it reads no page and holds none. None where it cannot be
    told: not Linux, no regular file, an empty one, any failure. (mincore tells the page cache of a file only to
    its owner or to one who may write it: else it says not cached, and a release drops once, as before.)"""
    if not sys.platform.startswith("linux"):
        return None
    try:
        libc = _libc()
        descriptor = _open(path)
    except Exception:
        return None
    try:
        status = os.fstat(descriptor)
        if not stat.S_ISREG(status.st_mode) or status.st_size <= 0:
            return None
        size, page = status.st_size, mmap.PAGESIZE
        address = libc.mmap(None, size, mmap.PROT_READ, mmap.MAP_SHARED, descriptor, 0)
        if address is None or address == ctypes.c_void_p(-1).value:
            return None
        try:
            cached = looked = 0
            for first, count in sample_windows(-(-size // page)):
                vector = (ctypes.c_ubyte * count)()
                if libc.mincore(address + first * page, count * page, vector) != 0:
                    return None
                cached += sum(byte & 1 for byte in vector)
                looked += count
            return cached / looked
        finally:
            libc.munmap(address, size)
    except Exception:
        return None
    finally:
        os.close(descriptor)


def drop_released(path, drop: Callable | None = None, resident: Callable | None = None) -> dict:
    """The pages of a part whose engine is gone dropped, and dropped again while they stay.

    An engine's mapping can outlive the engine: an address space is torn down when its last user reference goes.
    On WSL's 6.18 kernel a frontier v6 session with 4 or more threads and --prefetch that ends within about 0.1 s
    of its start leaves its index mapped (/proc/meminfo Mapped) for 30-80 ms after it has been reaped, and
    DONTNEED drops no mapped page: most likely the reference the kernel takes when the prefetch thread, the fifth,
    grows the process's own futex hash (Linux 6.18's kernel/futex/core.c: futex_ref_drop's mmget, given back by
    mmput_async one or two RCU grace periods later). So the share still cached is measured (resident_share) and
    the drop given again after 5 ms, 10 ms, 20 ms, ... while more than GONE_SHARE stays, for at most
    SETTLE_SECONDS. It runs in the thread of the part's search, before the next part starts (usually 5-100 ms).

    `drop` and `resident` default to drop_pages and resident_share; a `drop` given without `resident` (a test's,
    which drops nothing) is given once. The answer: "released" (the hint was given) and, where the share can be
    measured, "left" (the share after the last drop), "tries" and "waited_seconds"."""
    if drop is None:
        drop, resident = drop_pages, resident or resident_share
    outcome: dict = {"released": bool(drop(path))}
    if not outcome["released"] or resident is None:
        return outcome
    share = resident(path)
    if share is None:
        return outcome
    tries, step, began = 1, SETTLE_FIRST_SECONDS, time.monotonic()
    while share > GONE_SHARE and time.monotonic() - began < SETTLE_SECONDS:
        time.sleep(step)
        step = min(step * 2, SETTLE_MAX_STEP_SECONDS)
        drop(path)
        tries += 1
        share = resident(path)
        if share is None:
            break
    outcome.update(left=None if share is None else round(share, 3), tries=tries,
                   waited_seconds=round(time.monotonic() - began, 3))
    return outcome


def read_once(path, *, stop: Callable[[], bool] = lambda: False,
              free: Callable[[], int | None] | None = None) -> dict:
    """Read a regular file once, from start to end, so that its pages are in the page cache: only when the free
    memory holds it and SPARE_BYTES more, and only while SPARE_BYTES stay free (asked again every RECHECK_BLOCKS
    blocks: another program may take memory meanwhile). stop() is asked before each block. The answer says what
    happened."""
    outcome: dict = {"read": False}
    try:
        descriptor = _open(path)
    except OSError as error:
        outcome["reason"] = f"cannot open it: {error.strerror or error}"
        return outcome
    try:
        status = os.fstat(descriptor)
        if not stat.S_ISREG(status.st_mode):
            outcome["reason"] = "no regular file"
            return outcome
        size = outcome["size_bytes"] = status.st_size
        available = outcome["free_bytes"] = (free or free_memory)()
        if available is None:
            outcome["reason"] = "free memory unknown"
            return outcome
        if available < size + SPARE_BYTES:
            outcome["reason"] = "free memory too small"
            return outcome
        if getattr(os, "O_NONBLOCK", 0):
            os.set_blocking(descriptor, True)
        if hasattr(os, "posix_fadvise"):
            try:
                os.posix_fadvise(descriptor, 0, 0, os.POSIX_FADV_SEQUENTIAL)
            except OSError:
                pass
        buffer = memoryview(bytearray(BLOCK_BYTES))  # only once the file is to be read
        done, blocks, started = 0, 0, time.monotonic()
        with open(descriptor, "rb", buffering=0, closefd=False) as stream:
            while True:
                if stop():
                    outcome["reason"] = "stopped"
                    break
                if blocks and blocks % RECHECK_BLOCKS == 0:
                    left = (free or free_memory)()
                    if left is None or left < SPARE_BYTES:
                        outcome["reason"], outcome["free_bytes_at_stop"] = "free memory fell below the spare", left
                        break
                count = stream.readinto(buffer)
                if not count:
                    outcome["read"] = True
                    break
                done += count
                blocks += 1
        outcome["read_bytes"], outcome["read_seconds"] = done, round(time.monotonic() - started, 2)
        return outcome
    finally:
        os.close(descriptor)


_RECORD_LOCK = threading.Lock()


def note(record: Path, entry: dict) -> None:
    """One JSON line appended to a record file; never raises (the record of a hint): neither the line's
    making nor its writing."""
    try:
        line = json.dumps(entry, sort_keys=True) + "\n"
        with _RECORD_LOCK, Path(record).open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(line)
    except Exception:
        pass


def release_part(path, record: Path, entry: dict, drop: Callable | None = None,
                 resident: Callable | None = None) -> None:
    """The pages of a part whose search has ended (its engine, which mapped them, is gone) dropped
    (drop_released), and what was done noted in `record` (`entry` and drop_released's answer). Never raises: a
    hint."""
    entry = dict(entry, time_unix=round(time.time(), 1))
    try:
        entry.update(drop_released(path, drop, resident))
    except Exception as error:
        entry["error"] = repr(error)
    note(record, entry)


class FinishedParts:
    """Greedy by levels (runtime/greedy_jobs.py): a part's pages dropped once its search has ended, when the
    engine reads its index in place and the database does not fit in memory (fits_in_memory unless `release` is
    given), but for the parts that start the next pass (finished(..., keep=True)): those are dropped once that
    pass has searched them, or at end(), when no pass follows in the group, unless the next group's first pass
    starts with them (end(keep=...)). Each drop is noted in `record`; never raises. `drop` and `resident`:
    drop_released's."""

    def __init__(self, indexes: dict, record: Path, *, in_place: bool, release: bool | None = None,
                 drop: Callable | None = None, resident: Callable | None = None) -> None:
        self.indexes, self.record, self._drop, self._resident = dict(indexes), Path(record), drop, resident
        self.enabled = bool(in_place) and (not fits_in_memory(list(self.indexes.values())) if release is None
                                           else bool(release))
        self.held: set = set()  # kept for the pass that follows
        self._lock = threading.Lock()  # the parts of a pass end in several threads (sliding_window)

    def finished(self, part, name: str, keep: bool) -> None:
        """The search of `part` in pass `name` has ended (its session is gone)."""
        if not self.enabled:
            return
        with self._lock:
            if keep:
                self.held.add(part)
                return
            self.held.discard(part)
        release_part(self.indexes[part], self.record, {"pass": name, "part": part}, self._drop, self._resident)

    def end(self, keep=()) -> None:
        """No pass follows in this group: the parts kept for one are dropped too, but for those in `keep`: the
        parts the next group's first pass starts with. After a job's last group they stay for the next
        job, whose first pass starts with them as well; clean page cache, the first memory the kernel takes back."""
        if not self.enabled:
            return
        with self._lock:
            parts, self.held = sorted(self.held - set(keep)), set()
        for part in parts:
            release_part(self.indexes[part], self.record, {"pass": "end", "part": part}, self._drop, self._resident)


class PartReadAhead:
    """The read-ahead of one pass over a database's parts (runtime/parallel_parts.sliding_window).

    start(number) just before part `number` (1, 2, ...) is searched; the search wrapped by searching(), which says
    when it has ended; close() once the pass has ended (also on a failure or Stop). log(number) is the file the
    part's engine writes its stderr to; indexes[number - 1] is the part's index file.

    in_place: the engine reads its index in place: its own pages are kept while it searches, and dropped
    once its search has ended when `release` (the database does not fit in memory; fits_in_memory unless given),
    by drop_released (`resident` is its).
    """

    def __init__(self, indexes, log: Callable[[int], Path], record: Path, stage: str, *, in_place: bool = False,
                 release: bool | None = None, drop: Callable | None = None, read: Callable | None = None,
                 free: Callable[[], int | None] | None = None, resident: Callable | None = None) -> None:
        # drop_pages, read_once and free_memory unless given (looked up when used)
        self.indexes = [str(index) for index in indexes]
        self.log, self.record, self.stage = log, Path(record), stage
        self.in_place = bool(in_place)
        self.release = self.in_place and (not fits_in_memory(self.indexes) if release is None else bool(release))
        self._drop, self._read, self._free, self._resident = drop, read, free, resident
        self._lock = threading.Lock()
        self._note_lock = threading.Lock()  # the record's writes; never the lock start/finished/close take
        self._started: set[int] = set()
        self._searched: set[int] = set()  # parts whose search has ended
        self._ended: dict[int, threading.Event] = {}  # set when the part's search or the pass has ended
        self._closed = False
        self._threads: list[threading.Thread] = []

    def __enter__(self) -> "PartReadAhead":
        return self

    def __exit__(self, *exception) -> None:
        self.close()

    def start(self, number: int) -> None:
        """Part `number` is about to be searched. Never raises: the read-ahead is a hint."""
        try:
            ended = threading.Event()
            with self._lock:  # one lock with close(): a part started after it gets no thread
                self._started.add(number)  # a read of this part ahead stops at its next block
                if self._closed:
                    return
                self._ended[number] = ended
            if number >= len(self.indexes):
                return  # a pass's last part: nothing after it to read, its pages stay
            log = self.log(number)
            log.unlink(missing_ok=True)  # an earlier attempt's log would say at once that the index is in memory
            thread = threading.Thread(target=self._run, args=(number, log, ended),
                                      name=f"metapool-read-ahead-{number}", daemon=True)
            thread.start()
            with self._lock:
                self._threads.append(thread)
        except Exception:
            pass  # no thread to be had (a pids limit), a log it cannot remove: the part is loaded as before

    def searching(self, search: Callable[[int, int], None]) -> Callable[[int, int], None]:
        """search(number, threads) that tells this read-ahead when the part's search has ended."""
        def wrapped(number: int, threads: int) -> None:
            try:
                search(number, threads)
            finally:
                self.finished(number)
        return wrapped

    def finished(self, number: int) -> None:
        with self._lock:
            self._searched.add(number)
            ended = self._ended.get(number)
        if ended is not None:
            ended.set()
        if self.release:
            self._release(number)

    def _release(self, number: int) -> None:
        """The part's search has ended, its engine is gone: its pages are dropped now, before the next part
        starts, so that it is read into that memory. The record is written by a thread of its own: a stalled
        write holds up nothing. Never raises: a hint."""
        entry: dict = {"stage": self.stage, "part": number, "time_unix": round(time.time(), 1)}
        try:
            entry.update(drop_released(self.indexes[number - 1], self._drop, self._resident))
        except Exception as error:
            entry["error"] = repr(error)
        try:
            thread = threading.Thread(target=self._note, args=(entry,), name=f"metapool-read-ahead-release-{number}",
                                      daemon=True)
            thread.start()
            with self._lock:
                self._threads.append(thread)  # close() waits for it as for a read
        except Exception:
            pass

    def close(self) -> None:
        with self._lock:
            self._closed = True
            events, threads = list(self._ended.values()), list(self._threads)
        for ended in events:
            ended.set()
        deadline = time.monotonic() + JOIN_SECONDS
        for thread in threads:  # a read stops within a block; a stalled disk is not waited for
            thread.join(max(0.0, deadline - time.monotonic()))

    def _why_not(self, number: int, what: str) -> str:
        with self._lock:
            return what if number in self._searched or not self._closed else "the pass ended"

    def _stop_reading(self, following: int) -> bool:
        with self._lock:
            return self._closed or following in self._started

    @staticmethod
    def _loaded(log: Path, ended: threading.Event) -> bool:
        """True once the engine's log says its index is in memory; False when its search (or the pass) ended first:
        the next part is about to start then, and its engine reads it itself."""
        while not ended.is_set():
            try:
                with log.open("rb") as stream:
                    if LOADED.search(stream.read(LOG_HEAD_BYTES)):
                        return not ended.is_set()
            except OSError:
                pass  # not written yet
            ended.wait(POLL_SECONDS)
        return False

    def _run(self, number: int, log: Path, ended: threading.Event) -> None:
        began = time.monotonic()
        entry: dict = {"stage": self.stage, "part": number, "next": number + 1, "time_unix": round(time.time(), 1)}
        try:
            if not self._loaded(log, ended):
                entry["skipped"] = self._why_not(number, "its search ended before the line came")
                return
            entry["loaded_after_seconds"] = round(time.monotonic() - began, 2)
            if ended.is_set():  # the search or the pass ended meanwhile: nothing more to do
                entry["skipped"] = self._why_not(number, "its search ended before the line came")
                return
            if self.in_place:
                entry["in_place"] = True  # the engine's pages are its index: kept
            else:
                entry["own_pages_dropped"] = bool((self._drop or drop_pages)(self.indexes[number - 1]))
            following = number + 1
            if self._stop_reading(following):
                entry["skipped"] = self._why_not(following, "the next part had started")
                return
            entry.update((self._read or read_once)(self.indexes[following - 1],
                                                   stop=lambda: self._stop_reading(following), free=self._free))
        except Exception as error:  # a hint: nothing of the job depends on it
            entry["error"] = repr(error)
        finally:
            self._note(entry)

    def _note(self, entry: dict) -> None:
        try:  # never raises: neither the line's making nor its writing
            line = json.dumps(entry, sort_keys=True) + "\n"
            with self._note_lock, self.record.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(line)
        except Exception:
            pass
