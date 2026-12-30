"""The tables of a finished search, several at a time.

After the search a job writes the report of all its reads and, for each sample of a batch, a report and Kaiju's own
files (results/report.py, results/kaiju_outputs.py). Each is made from files that nobody changes any more and written
into a folder of its own, so they need not wait for one another. They used to: for a million reads in 4 samples 175 of
the 210 seconds after the search went one after another through 4 reports and 43 programs of Kaiju's, each on one
processor.

Now the report of all reads is made in a process of its own while the batch is split; then each sample, its report and
its Kaiju files, in one more (runtime/helpers.py); and of Kaiju's programs as many run at a time as the processors of
the job and its memory limit allow. The functions and the programs with their arguments are the same, so the files are.
A small analysis, one with little memory, and any on Windows make them one after another, here.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

from metapool.engines.kaiju.registry import known_digests
from metapool.results.report import ReportError, build_report
from . import helpers

REPORT_MB = 160             # memory of a helper that makes a report, beside Kaiju's programs: more than it took, 36 MiB
#                             for a million reads (its table is a file, SQLite's)
AT_ONCE = 16                # helpers, at most
FREE_SHARE = 0.75           # of the memory that is free now: other programs run on this computer too
WORTH_READS = 50_000        # a report of so many reads takes over a second, a helper starts in half of one
WORTH_TAXONOMY = 50 * 2 ** 20  # and so do Kaiju's programs for one sample with a taxonomy of so many bytes


@dataclass(frozen=True)
class FinalTables:
    """What the reports and Kaiju's files of one job are made from. A helper gets it as it is, pickled."""
    results: Path           # results.partial, with classification.tsv and reads.jsonl
    profile_mode: str
    paired: bool
    names: Path | None
    nodes: Path
    provenance: dict
    experimental: bool
    execution_mode: str
    postprocess: object     # results.kaiju_outputs.Postprocess, or None
    taxonomy_cache: Path
    labels: tuple = ()      # of a batch's samples
    objects: tuple = ()     # and their reads
    programs: int = 1       # of Kaiju's, at a time for one sample

    def all_reads(self, check) -> None:
        build_report(self.results / "classification.tsv", self.results / "reads.jsonl", self.results / "report",
                     profile_mode=self.profile_mode, paired=self.paired, names=self.names, nodes=self.nodes,
                     provenance=self.provenance, experimental=self.experimental, execution_mode=self.execution_mode,
                     taxonomy_cache=self.taxonomy_cache, check_cancelled=check)

    def sample(self, number: int, check) -> dict:
        from metapool.results.batch import sample_tables
        return sample_tables(self.results, number, self.labels[number - 1], self.objects[number - 1],
                             profile_mode=self.profile_mode, paired=self.paired, names=self.names, nodes=self.nodes,
                             provenance=self.provenance, execution_mode=self.execution_mode,
                             postprocess=self.postprocess, taxonomy_cache=self.taxonomy_cache, at_once=self.programs,
                             check_cancelled=check)

    def here(self, kind: str, *task):
        return getattr(self, kind)(*task)


def tables_helper(context, tables: FinalTables):
    """The setup of a helper (helpers.Setup)."""
    return tables.here


def plan(threads: int, limit_mb: float | None, free_mb: float | None, *, reads: int, samples: int, nodes: Path,
         names: Path | None) -> tuple[int, int, int]:
    """(processes for the reports, Kaiju's programs at a time in each of them, the same for the files of the whole
    batch, when nothing else runs). limit_mb: the job's memory limit; free_mb: what is free now, None if unknown."""
    from metapool.results.kaiju_outputs import program_mb, programs_at_once
    rooms = [room for room in (limit_mb, None if free_mb is None else free_mb * FREE_SHARE) if room is not None]
    memory_mb = min(rooms, default=None)
    if names is None:  # Kaiju's programs need the names: only the reports are made
        program, alone = 0.0, 1
    else:
        program, alone = program_mb(nodes, names), programs_at_once(nodes, names, processors=threads, memory_mb=memory_mb)
    large = reads >= WORTH_READS or names is not None and nodes.stat().st_size >= WORTH_TAXONOMY
    if samples < 2 or not large:
        return 1, alone, alone
    count = helpers.how_many(samples + 1, threads, most=AT_ONCE, budget_mb=memory_mb, task_mb=REPORT_MB + program, worth=1)
    if count == 1 or names is None:
        return count, alone, alone
    return count, programs_at_once(nodes, names, processors=max(1, round(threads / count)),
                                   memory_mb=None if memory_mb is None else memory_mb / count - REPORT_MB), alone


def write_tables(tables: FinalTables, *, reads: int, threads: int, limit_mb: float | None, free_mb: float | None,
                 log: Path, check, tell) -> dict | None:
    """Everything between the checked classification and the certificate: `report/`, and Kaiju's files of the only
    sample, or `samples/` and `batch/`. Returns the batch's index (None without a batch).
    log: where helpers write what goes wrong; tell(message): shows what is being done."""
    batch = len(tables.labels) > 1
    count, programs, alone = plan(threads, limit_mb, free_mb, reads=reads, samples=len(tables.labels),
                                  nodes=tables.nodes, names=tables.names)
    tables = replace(tables, programs=programs)
    known = ()
    if count > 1 and tables.names is not None:
        # The index of the taxonomy is made once, before anybody needs it: each helper would make it for itself.
        from metapool.results.taxonomy_cache import TaxonomyCacheError, cached_taxonomy
        try:
            index = cached_taxonomy(tables.nodes, tables.names, tables.taxonomy_cache, check)
        except TaxonomyCacheError as error:
            raise ReportError(str(error)) from error  # as build_report says it
        known, _ = known_digests([tables.nodes, tables.names, index])
    group = helpers.start(count, helpers.Setup(__name__, "tables_helper", (tables,), known), tables.here,
                          folder=tables.results, log=log, check=check)
    try:
        group.submit("all_reads")
        index = None
        if batch:
            from metapool.results.batch import split_batch
            tell("Splitting the batch into samples")

            def samples() -> list[dict]:
                lines = [group.submit("sample", number) for number in range(1, len(tables.labels) + 1)]
                group.wait()  # the report of all reads too: a failure there ends the job as well
                return [line.result() for line in lines]
            index = split_batch(
                tables.results, sample_objects=list(tables.objects), labels=list(tables.labels),
                profile_mode=tables.profile_mode, paired=tables.paired, names=tables.names, nodes=tables.nodes,
                provenance=tables.provenance, execution_mode=tables.execution_mode, postprocess=tables.postprocess,
                taxonomy_cache=tables.taxonomy_cache, at_once=alone, tables=samples, check_cancelled=check)
        elif tables.postprocess is not None and tables.names is not None:
            from metapool.results.kaiju_outputs import build_kaiju_outputs
            tell("Writing Kaiju files, summaries and Krona")
            build_kaiju_outputs(tables.results / "kaiju", report=tables.results / "report",
                                classification=tables.results / "classification.tsv",
                                metadata=tables.results / "reads.jsonl", nodes=tables.nodes, names=tables.names,
                                postprocess=tables.postprocess, label=tables.labels[0], at_once=programs,
                                check_cancelled=check)
        group.close()
    except BaseException:
        group.abort()
        raise
    return index
