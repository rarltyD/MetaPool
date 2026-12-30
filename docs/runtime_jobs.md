# Jobs: pinning, checkpoints, stop and resume

`runtime/jobs.py` (`JobController`) runs a real job inside the Linux worker; the window only receives short
`ProgressEvent`s and the paths of the tables. `create(JobSpec(...))` returns an ID, `execute(id)` runs it,
`cancel()` stops the current engine process, `load(id)` and `list_runs()` return the state, the counters and
`can_resume`.

## Modes

| `JobSpec.mode` | What it does | Needs |
|---|---|---|
| `monolithic` | plain Kaiju on a database of one part | an upstream or patched engine (its ordinary branch) |
| `mem_replay` | MEM v2 over all parts: pass 1 `-W` and pass 2 `-Q` per part, merged by `mpmem` (`runtime/mem_v2_jobs.py`, [mem_v2_design.md](mem_v2_design.md)) | the `mem-lengths-v1` build and the database's packed proteins |
| `greedy_replay` | Greedy over all parts: one global queue in `mpgreedy`, every request answered by every part (`runtime/greedy_jobs.py`, [greedy_frontier_v3.md](greedy_frontier_v3.md)) | the `greedy-frontier-v3` build and the database's packed proteins |

A required patched build is never silently replaced by an ordinary one; a monolithic job on a database of several
parts is refused. Which method a database is for is chosen on the database tab (`database/methods.py`).

## What a job pins

`runs/<id>/manifest.json` holds the parameters, the mode, the inputs, the engine build and runtime, the upstream
commit, the database package, the taxonomy, the order of all parts and their SHA-256; its own checksum is kept
apart. These values are never rewritten on stop or resume. Before each execution the inputs, the engine, the
database and the settings are checked again; a changed file — even with a new, correct package checksum — needs a
new analysis. The manifest also records the execution context and the original input receipts; resume never
switches to another runtime.

Input preparation gives every read or pair its own ordinal. Repeated original names stay separate objects. Both
sides of a pair share one ID; `reads.jsonl` keeps both original headers. Mismatched names or a different number of
R1/R2 records are refused. A pair counts as one object in the report.

## Checkpoints

- **MEM v2:** every stage of every part (pass 1, the decision, pass 2) has a checkpoint with a SHA-256 pin. Pass 1
  of a part is folded into the running maximum at once (`mpmem fold`) and its output removed. A stopped job resumes
  after its last finished part.
- **Greedy:** reads go in chunks; a chunk is certified only after every one of its objects has been searched in
  every part. The checkpoint holds the manifest identity, the ordinals, every file with its SHA-256 and size, and
  the verified completeness of the classification, the best scores and the coverage. An unexpected, changed or
  incomplete file in a finished chunk is refused; an unfinished chunk is recomputed; finished chunks never change.
  In Greedy by levels the chunks of a group are published together, once all of them are checked and on the disk.
- **Several parts at once** (`runtime/parallel_parts.py`): within a stage, up to N Kaiju processes run while the
  merge takes the finished parts strictly in their order, so the result is byte-identical whatever N is. N comes from
  the memory limit and the CPU threads.

- **Python work in helper processes** (`runtime/helpers.py`): the chunks of Greedy by levels are prepared and sealed,
  and the final tables made, by a few more interpreters of the job, which it starts for that and ends with it. The job's
  own process keeps the order and every decision. Each helper runs its programs within its share of the memory limit and
  is told the SHA-256 of the pinned files the job has read. A stop, a failure or the end of the job, `kill -9` included,
  ends the helpers and what they run; a job resumed at once stops what is still there. A small job and one with little
  memory do all of it in one process, with the same files as the outcome (so do the jobs of the unit tests on Windows; an
  analysis itself always runs in Linux). `METAPOOL_HELPERS=<n>` gives the number for checks (1: none).

A cancelled process's partial output is never a checkpoint or a result. Checkpoints certify complete local outputs,
not algorithmic equivalence (that is [equivalence_report.md](equivalence_report.md)).

One job runs once at a time: an OS file lock (`flock`) guards it and is released when the process ends, including a
crash. A saved `running`/`finalizing` state can be resumed once its owner is gone; a second worker never changes a
running job.

## Results

Publishing happens only after every part. A temporary folder gets the classification, the original names, the
summary, the TSV/CSV tables, the HTML and SQLite report, `resources.json` and, for Greedy,
`greedy_best_scores.jsonl` (the best score before E-value) and `greedy_coverage.jsonl` (every part confirmed for
every object). For each sample of a batch and for the batch Kaiju's own programs and Krona write their files too;
the report of all reads, the samples and those programs are made several at a time (`runtime/final_tables.py`), by
the processors and the memory limit of the job. `completion.json` pins their checksums and the configuration. Renaming
`results.partial` to `results` is the point of publication; a stop, an engine error, an incomplete output or a report
error leaves no final folder. Opening a finished job checks its certificate and runs no Kaiju command.

The Windows side receives only this verified bundle ([wsl_worker_contract.md](wsl_worker_contract.md)). A short refusal
of a rename or replace by a lock (`core/files.py`) is retried with growing pauses (about 6 s in all), checking for a
stop before each try; a lasting refusal stays an error.

## Resources

- The RAM limit (`platform/process.py`) counts the private memory of the running engines (RssAnon + RssShmem) and
  stops a job that would exceed it. **A limit refuses or stops a job; it never drops candidates, occurrences or
  reads.** The MEM and Greedy builds over parts read each part's index in place
  (mapped from its file): those pages are page cache, which the limit does not count. The planner still reserves
  each part's forecast, so a job holds as many parts at once as before; the job's preflight warnings say so, after
  the limit's own line.
- Before the stages the free disk is checked; the preflight shows the input and index sizes, the available memory
  and the chosen limit. An FMI size is never presented as a promise of peak RAM.
- Every engine and coordinator command is journalled (`commands.jsonl`) with its time and the peak memory the limit
  saw; `runtime/resources.py` condenses this into `results/resources.json` and the run log.
- `tests/runtime/check_resume.py` stops and resumes MEM and Greedy jobs at several points and compares the results
  with the monolith.
