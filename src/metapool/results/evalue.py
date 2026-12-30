"""Exact constants from the audited Kaiju 1.10.3 ConsumerThread.hpp.

The extra full-reference check leaves local stock filtering enabled. It is
necessary for Greedy partition experiments but cannot fix heuristic differences.
"""

import math
from typing import Mapping

from metapool.engines.kaiju.output import LocalResult

LAMBDA = 0.3176
LN_K = -2.009915479
LN_2 = 0.6931471805


def kaiju_evalue(score: int, db_length: float, query_length: float) -> float:
    if db_length < 0 or query_length < 0 or not all(map(math.isfinite, (db_length, query_length))):
        raise ValueError("Invalid E-value context")
    bitscore = (LAMBDA * score - LN_K) / LN_2
    return db_length * query_length * math.pow(2, -bitscore)


class GlobalEvalueFilter:
    def __init__(self, *, db_length: float, query_lengths: Mapping[str, float],
                 max_evalue: float = 0.01):
        if db_length < 0 or not math.isfinite(db_length):
            raise ValueError("Invalid full database length")
        if max_evalue <= 0 or not math.isfinite(max_evalue):
            raise ValueError("E-value cutoff must remain positive")
        self.db_length = db_length
        self.query_lengths = query_lengths
        self.max_evalue = max_evalue

    def __call__(self, result: LocalResult) -> LocalResult:
        if result.status == "U":
            return result
        try:
            query_length = self.query_lengths[result.object_id]
        except KeyError as error:
            raise ValueError(f"Missing E-value query context for {result.object_id}") from error
        if kaiju_evalue(result.metric, self.db_length, query_length) > self.max_evalue:
            return LocalResult(result.object_id, "U", 0, 0)
        return result
