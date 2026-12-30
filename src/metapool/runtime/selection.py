"""Which Kaiju build and execution order a job gets (the window and the command line).

One build per case, so nobody picks one by hand: a database of one index runs
plain upstream Kaiju; a database in parts runs the verified all-parts mode
(MEM replay with the runtime's MEM build, Greedy frontier with its pinned
Greedy build).
"""
from __future__ import annotations

from pathlib import Path

# MEM over parts is MEM v2 only (lengths + listing, C++ coordinator). The newest build the runtime has: the single pass over the
# index read in place, with its last checkpoint (v4 patchset), without (v3), the single pass
# (v2), else the two passes (v1). The names come from kaiju_pins, as in the worker's adapter.
from metapool.kaiju_pins import MEM_LENGTHS_PATCHSET as MEM_LAST_CHECKPOINT_PATCHSET
from metapool.kaiju_pins import MEM_LENGTHS_V3_PATCHSET as MEM_IN_PLACE_PATCHSET
from metapool.kaiju_pins import MEM_LENGTHS_V2_PATCHSET as MEM_SINGLE_PASS_PATCHSET
from metapool.kaiju_pins import MEM_LENGTHS_V1_PATCHSET as MEM_V2_PATCHSET
MEM_PATCHSETS = (MEM_LAST_CHECKPOINT_PATCHSET, MEM_IN_PLACE_PATCHSET, MEM_SINGLE_PASS_PATCHSET,
                 MEM_V2_PATCHSET)  # the newest first

NO_BUILD = "This Linux runtime has no Kaiju build for this case"


def complete_runtimes(home) -> list[Path]:
    """The MetaPool runtimes of a home folder, the oldest first: metapool-wsl-runtime-v<number> with the manifest,
    the last file an installation writes (a folder that a power cut left half installed was taken)."""
    found = []
    for path in Path(home).glob("metapool-wsl-runtime-v*"):
        number = path.name.rsplit("-v", 1)[1]
        if number.isascii() and number.isdigit() and (path / "worker-manifest.json").is_file():
            found.append((int(number), path))
    return [path for _, path in sorted(found)]


def auto_build(engines: dict, parts: int, search: str, pinned: dict) -> tuple[str, str]:
    """(build ID, execution mode) for a database of `parts` parts and a search
    ("mem" or "greedy"). engines: the runtime's catalogue {build ID: engine.json};
    pinned: {"upstream": build ID, "greedy": build ID} of the runtime's roles.
    ValueError(NO_BUILD) when the runtime lacks the build."""
    if parts == 1:
        build = pinned.get("upstream") or next(
            (key for key, data in engines.items() if not data.get("patchset")), None)
        execution = "monolithic"
    elif search == "mem":
        build = next((key for patchset in MEM_PATCHSETS
                      for key, data in engines.items() if data.get("patchset") == patchset), None)
        execution = "mem_replay"
    else:
        build = pinned.get("greedy")
        execution = "greedy_replay"
    if not build or build not in engines:
        raise ValueError(NO_BUILD)
    return build, execution
