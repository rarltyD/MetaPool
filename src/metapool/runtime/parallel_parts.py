"""Several database parts searched at once, finished strictly in part order.

The Kaiju runs of a stage are independent per part; only the step that merges a
part's output into the running state (mpmem fold / collect) depends on the
order. A sliding window keeps up to N Kaiju processes running: as soon as one
part's search ends, the next part starts, while the merge consumes finished
parts in their own order. The merged result is therefore byte-identical to
searching the parts one at a time, whatever the number in parallel.

N comes from the memory limit: what remains after a reserve, divided by what
one part needs, and never more than the CPU threads (each Kaiju gets at least
one) or the number of parts. The limit is enforced on the sum of the running
engines' resident memory (platform/process.py).
"""
from __future__ import annotations

from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import Callable, Iterable

RESERVE_MIN_MB = 8 * 1024  # left for the merge tools, Python and the system
RESERVE_SHARE = 0.10


def reserve_mb(budget_mb: float) -> float:
    return max(RESERVE_MIN_MB, budget_mb * RESERVE_SHARE)


def parts_at_once(budget_mb: float, part_mb: float, threads: int, total: int) -> int:
    """How many parts are searched at the same time (at least 1).

    A limit below one part is refused before the job starts (jobs._memory_need);
    a limit that holds one part but not the reserve as well keeps today's one
    part at a time."""
    if part_mb <= 0 or total < 1:
        return 1
    by_memory = int((budget_mb - reserve_mb(budget_mb)) // part_mb)
    return max(1, min(by_memory, max(1, threads), total))


def thread_shares(threads: int, count: int) -> list[int]:
    """CPU threads of each of the `count` slots; together exactly `threads`."""
    count = max(1, min(count, max(1, threads)))
    base, extra = divmod(max(1, threads), count)
    return [base + (1 if slot < extra else 0) for slot in range(count)]


def compact(numbers: Iterable[int]) -> str:
    """1,2,3,5,7,8 → «1–3, 5, 7–8»."""
    values = sorted(set(numbers))
    ranges, start = [], None
    for index, value in enumerate(values):
        if start is None:
            start = value
        if index + 1 == len(values) or values[index + 1] != value + 1:
            ranges.append(str(start) if start == value else f"{start}–{value}")
            start = None
    return ", ".join(ranges)


def sliding_window(numbers: list[int], parallel: int, threads: int, *,
                   search: Callable[[int, int], None], merge: Callable[[int], None],
                   before_start: Callable[[int], None] = lambda number: None,
                   progress: Callable[[list[int], int], None] = lambda running, merged: None,
                   check: Callable[[], None] = lambda: None,
                   stop_running: Callable[[], None] = lambda: None) -> None:
    """search(number, threads) runs in a worker thread; merge(number) in this
    thread, in the order of `numbers`. before_start(number) runs here just
    before a part is searched (disk and pin checks, prefetch).

    A part may run ahead of the merge by at most 2 × parallel parts, so the
    outputs waiting on disk stay bounded. On the first failure (or Stop) the
    other engines are stopped and that first error is raised."""
    shares = thread_shares(threads, parallel)
    free = deque(range(len(shares)))
    waiting = deque(numbers)
    running: dict[Future, tuple[int, int]] = {}  # future -> (number, slot)
    searched: set[int] = set()
    merged = 0
    lookahead = 2 * len(shares)
    first_error: BaseException | None = None
    with ThreadPoolExecutor(max_workers=len(shares), thread_name_prefix="metapool-part") as pool:
        try:
            while merged < len(numbers):
                check()
                while (waiting and free
                       and numbers.index(waiting[0]) - merged < lookahead):
                    number = waiting.popleft()
                    before_start(number)
                    slot = free.popleft()
                    running[pool.submit(search, number, shares[slot])] = (number, slot)
                progress(sorted(number for number, _ in running.values()), merged)
                if numbers[merged] in searched:
                    merge(numbers[merged])
                    merged += 1
                    continue
                done, _ = wait(list(running), timeout=0.5, return_when=FIRST_COMPLETED)
                for future in done:
                    number, slot = running.pop(future)
                    free.append(slot)
                    future.result()  # the part's own error, if any
                    searched.add(number)
        except BaseException as error:
            first_error = error
        if first_error is not None:
            # Siblings are stopped; their own errors (killed engines) are not the cause. Again
            # while any still runs: an engine that started as the first stop went out was not in
            # it and would run its whole part.
            stop_running()
            while running and wait(list(running), timeout=0.5).not_done:
                stop_running()
            for future in list(running):
                try:
                    future.result()
                except BaseException:
                    pass
            raise first_error
