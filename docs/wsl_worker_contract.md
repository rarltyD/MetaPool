# The Windows window and the Linux worker

The window runs on Windows; every Kaiju job runs in the pinned Linux worker inside the WSL system
`MetaPool-Ubuntu-24.04` (user `metapool`). The client is `platform/wsl_client.py`, the worker `runtime/wsl_worker.py`.

On a computer that runs Linux itself ([linux.md](linux.md)) the same worker runs under the user's own account, started
without `wsl.exe`; the rest of this page holds there too. `platform/native.py` names what differs.

## Installation and pinning

- The window connects by `wsl-worker.json` (copies of every installed one in `wsl-workers/`): the distribution, the
  Linux user, the Python launcher and module, the native root, the runtime ID and hashes. WSL is started with an
  explicit `--user`; a refused account never falls back to root or to another backend.
- A runtime (`~/metapool-wsl-runtime-v<N>`) is a new native folder: the sources and tiny fixtures, the verified Kaiju
  engine packages and coordinators, and its own Python binary, standard library, extension modules, loader and shared
  libraries with their licences and provenance. Installing one does not change the active choice; choosing one is a
  separate step that first checks its version and hello, and a failure to save the choice keeps the previous
  connection. Earlier runtimes, engines and jobs are kept.
- The manifest pins the sources, fixtures, the Python bundle, the engine artifacts, the commit and patchsets, the
  Python and SQLite versions, the kernel, os-release, the account (user name, UID, home) and the ABI. Home, the
  runtime and the private Python may not be aliases or symlinks. This is not a snapshot of the whole OS: the kernel
  and bash stay dependencies. A changed environment refuses to start (pins are never rewritten); a new runtime is
  installed instead. There is no automatic update.
- New PCs, updates and the WSL disk carried between PCs: [new_pc_install.md](new_pc_install.md),
  [portable_disk.md](portable_disk.md).

## Ownership

The Linux worker alone owns the `JobController`, the run store and its `flock` locks, starts Kaiju and manages its
own native process groups. Prepared records, indexes, input copies, checkpoints and SQLite live on the Linux file
system. Windows keeps the original files, bounded views for the window and the verified exports; it never carries
its PIDs or locks into Linux and never rewrites native provenance paths.

## The protocol

JSON Lines over the worker's stdin/stdout. Operations: `hello`, `inspect`, `register_export_cache`, `catalog`,
`list_runs`, `install_tiny`, `build_database`, `preflight`, `create`, `execute`, `status`, `cancel`,
`export_results`, `compare_kaiju_out`. Control messages never contain commands.

- Unknown fields or operations, duplicate keys, non-finite numbers, a wrong protocol and messages above 1 MiB are
  refused. The progress queue holds at most 128 events.
- `hello` reports the capabilities: `build_database_v1`, `catalog_pagination_v1`, `bounded_export_cache_v1`,
  `greedy_replay_v1` (with the frontier session and listing), `sample_batch_v1`. The window refuses a mode the worker
  does not offer before a job is created.
- The history and the catalog come in bounded pages with a cursor; the catalog keeps every part ID and the
  source/context metadata and never changes the native manifests. One object too large for a page is an explicit
  refusal.
- `execute`, `build_database`, `preflight`, `create`, `export_results` and `compare_kaiju_out` run in a worker thread
  while a separate reader keeps accepting control messages, so a stop reaches them.
- Startup diagnostics are kept apart from the protocol: raw UTF-16 messages of `wsl.exe` are never taken as worker
  answers; the window tells a missing Linux account from a changed environment.

## Building a database

`build_database` accepts only pinned prepared FASTA, `nodes.dmp` and optional `names.dmp` on mapped local-drive
paths, pins the builder and creates a new database ID. Source receipts and the context go into the manifest before
its hash; the manifest is never appended to after publication. Every part is built from whole records with the
original ordinal ledger, and every source, the builder and each FMI are checked before publication. Publishing uses
`renameat2(RENAME_NOREPLACE)`, so a competing version is never replaced. The catalog skips service and non-canonical
folders (even with a ready manifest inside), refuses public symlinks and checks the folder name against the pinned
database ID. A late Stop never deletes a package already verified and published. Database formats:
[database_packages.md](database_packages.md).

## Jobs and results

Monolithic jobs, MEM over all parts and Greedy over all parts run in the pinned `JobController`
([runtime_jobs.md](runtime_jobs.md)): every read or pair, or every Greedy request, goes to every part; there is no
routing, no top-K and no stop after the first answer.

When a job completes, the worker checks its completion certificate and every artifact and copies the full result
bundle into a fresh staging folder inside the export cache the window registered (`work/wsl-client/<runtime_id>`;
the worker ties its marker, the marker's SHA, the client's and its own channel nonce to the runtime pins and checks
the marker before and after copying). The client independently checks the exact file set, hashes and sizes, the
context and certificate and the SQLite report, then publishes the bundle atomically; only then does the window show
the job as completed. Native absolute paths stay unchanged; the Windows path is kept in a separate view.

A failed transfer keeps the native completed job (the window shows failed, native state completed); fetching again
checks the bytes again. A damaged local copy does not block the history: an explicit retry moves the rejected bytes
to a quarantine folder and fetches a new verified copy. Opening a finished result runs no new analysis. RPC, hashing
and reports run in the background; Tk callbacks use bounded cached views. The Windows file layer uses extended
(`\\?\`) paths for I/O, while the window, the input provenance and the WSL path mapping use the ordinary form.

## Stop

A cancel belongs to the active `run_id` or build `task_id` of the same connection. The native runner creates its own
session and process group, checks the birth time, PID, process group and session, keeps the parent with
`waitid(WNOWAIT)`, sends TERM and then KILL, and waits for the live group to disappear before reaping the parent.
Daemons that left the group are not covered.
When the window's connection ends (EOF), the worker cancels the same way; the client then reports the completion as
unconfirmed, because the final answer was never delivered. A stopped job publishes no result and keeps its finished
checkpoints for Resume.
