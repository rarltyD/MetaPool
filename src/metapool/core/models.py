"""The GUI submits parameters, never shell command text or biological decisions."""

from dataclasses import dataclass
from enum import Enum
import math


class RunState(str, Enum):
    PREPARED = "prepared"
    RUNNING = "running"
    FINALIZING = "finalizing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class KaijuProfile:
    mode: str = "mem"
    min_length: int = 11
    min_score: int = 65
    mismatches: int = 3
    max_evalue: float = 0.01
    seg_filter: bool = True
    threads: int = 1

    def __post_init__(self):
        if self.mode not in {"mem", "greedy"}:
            raise ValueError("Kaiju mode must be mem or greedy")
        for value in (self.min_length, self.min_score, self.mismatches, self.threads):
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError("Kaiju lengths, scores, mismatches and threads must be integers")
            if value > 0x7fffffff:
                raise ValueError("Kaiju integer parameters must fit its signed 32-bit CLI parser")
        if not isinstance(self.seg_filter, bool):
            raise ValueError("SEG filter must be boolean")
        if isinstance(self.max_evalue, bool) or not isinstance(self.max_evalue, (int, float)):
            raise ValueError("E-value must be numeric")
        if self.min_length < 1 or self.min_score < 1 or self.mismatches < 0:
            raise ValueError("Invalid Kaiju thresholds")
        if self.threads < 1 or not math.isfinite(self.max_evalue) or self.max_evalue <= 0:
            raise ValueError("Invalid thread count or E-value")

    def arguments(self) -> list[str]:
        # Verbose output is necessary for the score/length contract. SEG and the
        # positive E-value remain exactly those selected for the control run.
        return ["-a", self.mode, "-m", str(self.min_length), "-s", str(self.min_score),
                "-e", str(self.mismatches), "-E", str(self.max_evalue),
                "-x" if self.seg_filter else "-X", "-z", str(self.threads), "-v"]
