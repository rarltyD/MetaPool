"""How many parts a database should have for a given PC.

Every read is searched in every part, so the work of an analysis grows with the
number of parts (47 parts of nr_euk: ~47 times the search of one whole index).
Parts should therefore be as large as the memory allows:

- searching one part keeps its index in memory: ~1.2 x the index file
  (results/greedy_replay.part_memory_mb);
- building one part (kaiju-mkbwt + mkfmi) needs ~2.25 x its index (a 4 GB part
  index needed ~9 GB, scripts/nr_euk_from_fmi.py);
- a reserve stays free: max(8 GiB, 10 %) as for MEM parts at once, but never
  more than half of the memory (a PC whose Linux has 8 GiB or less got no
  advice at all).

A Kaiju index is ~1.44 bytes per protein letter, ~1.37 x its protein FASTA
(nr_euk 2023: 187 GB index from 130 G letters / 137 GB FASTA).

BUILD_FACTOR holds for a few threads only. kaiju-mkbwt's peak grows with its
threads (mkbwt_peak_bytes below): it keeps the whole sequence (~the FASTA
size) and the record names and lengths, plus 8 bytes per suffix of every bucket
alive. Buckets are filled ahead (nbuckets/20 + threads, mkbwt.c:1034) and sorted
in parallel, but written one at a time, so sorted buckets wait for the disk;
more threads (and a slower disk) mean more of them. Measured on nr_euk 2026 part
(66.6 G letters, 181 M proteins, 70.7 GB FASTA), 15 threads: part0001 peaked at
235,278 MiB; part0002 was killed by Linux's OOM killer at 255,490 MiB with
251 GiB in WSL — the live buckets held over 35 % of the suffixes.
"""
from __future__ import annotations

import math
from pathlib import Path

from metapool.platform import native
from metapool.platform.disk import in_wsl

GIB = 1024 ** 3
SEARCH_FACTOR = 1.2
BUILD_FACTOR = 2.25
INDEX_PER_LETTER = 1.44
INDEX_PER_FASTA_BYTE = 1.37

# kaiju-mkbwt: share of the suffixes alive at the peak = BASE + PER_THREAD x threads.
# Provisional, from the two 15-thread runs above with a margin (15 threads: 0.41
# against > 0.355 measured); to be checked against the next measured run.
MKBWT_SHARE_BASE = 0.08
MKBWT_SHARE_PER_THREAD = 0.022
MKBWT_BYTES_PER_RECORD = 48  # name, length and pointers of each protein


def mkbwt_peak_bytes(letters: int, fasta_bytes: int, records: int, threads: int) -> int:
    """Forecast of kaiju-mkbwt's peak memory for one part (see the module docstring)."""
    if threads < 1 or letters < 0 or fasta_bytes < 0 or records < 0:
        raise ValueError("Letters, FASTA size and records must be non-negative and threads positive")
    share = min(1.0, MKBWT_SHARE_BASE + MKBWT_SHARE_PER_THREAD * threads)
    return int(fasta_bytes + MKBWT_BYTES_PER_RECORD * records + 8 * letters * share)


def build_reserve(available_bytes: float) -> float:
    """Memory left free while an index is built (the rest of Linux, the builder): 4 GiB or 5 %, but never more than half
    of what is free. On a PC of 8 GB, whose Linux has less than 4 GiB, the reserve was all of it, and no database
    was built there, not even MetaPool's own tiny example."""
    return max(min(4 * GIB, available_bytes / 2), 0.05 * available_bytes)


# a budget is also the limit at which the runner stops a command (private memory, sampled), so the room it
# gives keeps a margin for the forecast's error. kaiju-mkbwt's sampled peak was 1.2-1.42 times mkbwt_peak_bytes on
# parts of 27-109 M letters with 1 and 4 threads, up to 1.76 times on parts of 2 M letters (a few MiB of the
# program's own), and kaiju-mkfmi's 0.6-0.8 times; on nr_euk 2026 at
# 15 threads the forecast was above both peaks.
BUDGET_MARGIN = 1.5
BUDGET_OVERHEAD = 64 * 1024 ** 2


def budget_room(budget_bytes: int) -> int:
    """The largest forecast a budget admits: the budget less the overhead, over the margin."""
    return int((budget_bytes - BUDGET_OVERHEAD) / BUDGET_MARGIN)


def budget_needed(forecast_bytes: int) -> int:
    """The smallest budget that admits a forecast, in whole MiB."""
    return math.ceil((forecast_bytes * BUDGET_MARGIN + BUDGET_OVERHEAD) / 1024 ** 2) * 1024 ** 2


def build_room(available_bytes: int | None, budget_bytes: int | None) -> int | None:
    """What one index may use: Linux's available memory less the reserve, and no more than the budget (the RAM
    limit the build's processes run under) admits with its margin (budget_room). The reserve comes out of the
    available memory only: taken out of min(available, budget), a budget of 4 GiB or less would fit no index
    at all (the window's default Kaiju memory limit is 4 GiB; the worker builds the test databases with 1 GiB). None when neither is known."""
    limits = [budget_room(budget_bytes)] if budget_bytes is not None else []
    if available_bytes is not None:
        limits.append(int(available_bytes - build_reserve(available_bytes)))
    return min(limits) if limits else None


def mkbwt_threads(letters: int, fasta_bytes: int, records: int, requested: int,
                  available_bytes: int | None, budget_bytes: int | None = None) -> tuple[int, int]:
    """(threads, forecast bytes): the most threads, up to `requested`, whose forecast fits build_room. Unknown
    memory and no budget: the requested threads. ValueError when even one thread does not fit; its message names
    the limit that binds and what to do about it (for a budget: the limit that would admit one thread)."""
    room = build_room(available_bytes, budget_bytes)
    if room is None:
        return requested, mkbwt_peak_bytes(letters, fasta_bytes, records, requested)
    for threads in range(requested, 0, -1):
        forecast = mkbwt_peak_bytes(letters, fasta_bytes, records, threads)
        if forecast <= room:
            return threads, forecast
    need = mkbwt_peak_bytes(letters, fasta_bytes, records, 1)
    if budget_bytes is not None and room == budget_room(budget_bytes):
        # rounded up to 0.1 GiB: the window's int(GiB * 1024) MiB of that figure still admits the forecast
        required = math.ceil(budget_needed(need) / 1024 ** 2 / 1024 * 10) / 10
        raise ValueError(f"needs a Kaiju memory limit of at least {required:.1f} GiB even with one thread (a "
                         f"forecast of ~{need / GIB:.1f} GiB and a margin for its error), not "
                         f"{budget_bytes / GIB:.1f} GiB. Raise the Kaiju memory limit or build the database in "
                         "more parts")
    raise ValueError(f"needs ~{need / GIB:.1f} GiB even with one thread, but {available_bytes / GIB:.1f} GiB are "
                     f"available (less a reserve of {build_reserve(available_bytes) / GIB:.1f} GiB). Free memory"
                     + (", give WSL more memory (.wslconfig)" if in_wsl() or not native.HERE else "")
                     + " or build the database in more parts")


def linux_available_bytes(meminfo: str | Path = "/proc/meminfo") -> int | None:
    """MemAvailable of Linux now; None where there is no /proc/meminfo (Windows)."""
    try:
        for line in Path(meminfo).read_text(encoding="ascii").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def _reserve(ram_bytes: float) -> float:
    return max(min(8 * GIB, ram_bytes / 2), 0.10 * ram_bytes)


def plan_parts(index_bytes: float, search_ram_bytes: float, build_ram_bytes: float | None = None) -> dict:
    """Fewest parts whose index fits the search memory (and the build memory, when
    the database is built on a PC with build_ram_bytes)."""
    if index_bytes <= 0 or search_ram_bytes <= 0 or (build_ram_bytes or 0) < 0:
        raise ValueError("Index size and memory must be positive")
    limits = {"search": (search_ram_bytes - _reserve(search_ram_bytes)) / SEARCH_FACTOR}
    if build_ram_bytes:
        limits["build"] = (build_ram_bytes - _reserve(build_ram_bytes)) / BUILD_FACTOR
    parts = max(1, math.ceil(index_bytes / min(limits.values())))
    part = index_bytes / parts
    return {"parts": parts, "part_index_gb": part / 1e9, "search_ram_gb": part * SEARCH_FACTOR / 1e9,
            "build_ram_gb": part * BUILD_FACTOR / 1e9, "limited_by": min(limits, key=limits.get),
            "work_vs_whole_index": parts}


def index_bytes_from_fasta(fasta_bytes: float) -> float:
    return fasta_bytes * INDEX_PER_FASTA_BYTE
