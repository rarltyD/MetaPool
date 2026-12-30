"""GUI receives compact events and result paths, never millions of read rows."""

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from metapool.core.models import RunState


@dataclass(frozen=True)
class ProgressEvent:
    state: RunState
    completed_parts: int
    total_parts: int
    message: str
    result_path: Path | None = None


class ProgressSink(Protocol):
    def __call__(self, event: ProgressEvent) -> None:
        ...
