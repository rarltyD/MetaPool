"""«Debug…»: what analyses leave on the Linux disk, and deleting what is no longer needed
(runtime/cleanup.py, wsl_worker.cleanup_survey/cleanup, wsl_client.cleanup_survey/cleanup).

Never deleted: a running analysis (its lock is held), a completed analysis's job folder (results,
configuration, certificate), copies of reads an unfinished analysis needs, databases and program files,
the runtime the window uses, a newer runtime, a runtime a window is connected to."""
import json
import os
from pathlib import Path, PurePosixPath
import tempfile
import shutil
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from metapool.engines.kaiju.registry import sha256_file
from metapool.platform.process import ProcessCancelled
from metapool.platform.wsl_client import CLEANUP_UNSUPPORTED, WslClientError, WslJobController
from metapool.runtime import cleanup, wsl_worker
from metapool.runtime.store import JobError, RunStore, atomic_json, exclusive_file
from metapool.runtime.wsl_worker import WorkerError, WorkerService

HOUR = 3600
FAILED = "20261201-100000-aaaaaaaaaaaa"
SHARED_1 = "20261201-110000-bbbbbbbbbbbb"
SHARED_2 = "20261201-120000-cccccccccccc"
DONE = "20261202-100000-dddddddddddd"
RELEASED = "20261202-110000-eeeeeeeeeeee"
LEFTOVER = "20261203-100000-ffffffffffff"
FRESH = "20261209-100000-111111111111"
ORPHAN = "20261203-110000-222222222222"
A, B, D = "a" * 64, "b" * 64, "d" * 64


def age(path: Path, seconds: float) -> None:
    moment = time.time() - seconds
    os.utime(path, (moment, moment))


def make_import(root: Path, name: str, *, old=2 * HOUR) -> Path:
    folder = root / "imports" / name
    folder.mkdir(parents=True)
    (folder / "input.gz").write_bytes(b"R" * 4000)
    (folder / "receipt.json").write_text("{}", encoding="utf-8")
    age(folder, old)
    return folder


def make_job(store: RunStore, run_id: str, *, state: str, imports=(), old=HOUR, released=False) -> tuple[Path, Path]:
    run, work = store.paths(run_id)
    run.mkdir(parents=True)
    work.mkdir(parents=True)
    manifest = {"schema_version": 1, "run_id": run_id, "created_at": "2026-12-01T10:00:00Z",
                "spec": {"mode": "mem_replay", "profile": {"mode": "mem"}, "extra_samples": [["r1", "r2"]]},
                "database": {"parts": []},
                "inputs": {f"input{number}": {"path": str(store.project_root / "imports" / name / "input.gz"),
                                              "sha256": "0" * 64, "size_bytes": 4000}
                           for number, name in enumerate(imports, 1)}}
    atomic_json(run / "manifest.json", manifest)
    atomic_json(run / "manifest.sha256.json", {"sha256": sha256_file(run / "manifest.json")})
    atomic_json(run / "state.json", {"run_id": run_id, "state": state, "released": released,
                                     "error": "Kaiju failed: out of memory" if state == "failed" else None})
    (run / "logs").mkdir()
    (run / "logs" / "kaiju.log").write_text("log\n", encoding="utf-8")
    (work / "worker.lock").write_bytes(b"\0")
    (work / "inputs").mkdir()
    (work / "inputs" / "reads.fna").write_bytes(b"A" * 5000)
    (work / "parts").mkdir()
    (work / "parts" / "000001.tsv").write_bytes(b"P" * 3000)
    if state == "completed":
        (run / "results").mkdir()
        (run / "results" / "classification.tsv").write_bytes(b"C" * 2000)
        (run / "results" / "completion.json").write_text("{}", encoding="utf-8")
    for path in (run / "manifest.json", run / "state.json", run):
        age(path, old)
    return run, work


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.home = Path(self.temporary.name).resolve()
        self.root = self.home / "metapool-wsl-runtime-v3"
        self.store = RunStore(self.root)
        make_import(self.root, A)
        make_import(self.root, B)
        make_import(self.root, D)
        make_job(self.store, FAILED, state="failed", imports=[A])
        make_job(self.store, SHARED_1, state="cancelled", imports=[B])
        make_job(self.store, SHARED_2, state="running", imports=[B])        # interrupted: no lock held
        make_job(self.store, DONE, state="completed", imports=[D])
        make_job(self.store, RELEASED, state="completed", released=True)
        leftover = self.store.runs_root / LEFTOVER
        leftover.mkdir()
        (leftover / "commands.jsonl").write_text("{}\n", encoding="utf-8")
        age(leftover, 2 * HOUR)
        (self.store.runs_root / FRESH).mkdir()
        (self.store.work_root / ORPHAN).mkdir()
        (self.store.work_root / ORPHAN / "chunk.tsv").write_bytes(b"O" * 700)
        (self.store.work_root / "_taxonomy-cache").mkdir()
        (self.store.work_root / "_taxonomy-cache" / "index.sqlite").write_bytes(b"T" * 900)

    def tearDown(self):
        self.temporary.cleanup()

    def items(self):
        return {item["id"]: item for item in cleanup.survey(self.store)["items"]}


class SurveyTests(Fixture):
    def test_every_kind_with_what_deleting_it_frees(self):
        value = cleanup.survey(self.store)
        items = {item["id"]: item for item in value["items"]}
        size = cleanup.tree_bytes
        run, work = self.store.paths(FAILED)
        self.assertEqual(items[FAILED]["kind"], "unfinished")
        self.assertEqual(items[FAILED]["state"], "failed")
        self.assertEqual(items[FAILED]["error"], "Kaiju failed: out of memory")
        self.assertEqual(items[FAILED]["samples"], 2)
        self.assertEqual(items[FAILED]["spec"], {"mode": "mem_replay", "profile": {"mode": "mem"}})
        # its folders and the copy of reads only it uses
        self.assertEqual(items[FAILED]["bytes"], size(run) + size(work) + size(self.root / "imports" / A))
        # a copy of reads two unfinished jobs use is counted in neither
        run, work = self.store.paths(SHARED_1)
        self.assertEqual(items[SHARED_1]["bytes"], size(run) + size(work))
        self.assertEqual(items[SHARED_2]["kind"], "unfinished")
        # completed: only its working files can go; its results stay and are reported apart
        run, work = self.store.paths(DONE)
        self.assertEqual((items[DONE]["kind"], items[DONE]["bytes"], items[DONE]["results_bytes"]),
                         ("finished", size(work / "inputs") + size(work / "parts"), size(run / "results")))
        self.assertEqual(items[RELEASED]["kind"], "released")
        self.assertEqual((items[LEFTOVER]["kind"], items[LEFTOVER]["note"]), ("leftover", "no configuration"))
        # a job folder made a moment ago may be a create in progress: shown, not offered
        self.assertEqual((items[FRESH]["kind"], items[FRESH]["note"]), ("running", "being created"))
        self.assertEqual((items[ORPHAN]["kind"], items[ORPHAN]["note"]), ("leftover", "work folder without its job"))
        self.assertNotIn("_taxonomy-cache", items)
        self.assertEqual(value["caches_bytes"], size(self.store.work_root / "_taxonomy-cache"))
        self.assertEqual(value["imports"]["count"], 3)
        self.assertEqual(value["imports"]["free_bytes"], size(self.root / "imports" / D))    # only DONE used it
        self.assertIsNone(value["trash_bytes"])
        json.dumps(value)

    def test_a_held_lock_is_running_and_a_damaged_job_keeps_every_copy_of_reads(self):
        _, work = self.store.paths(FAILED)
        with exclusive_file(work / "worker.lock"):
            self.assertEqual(self.items()[FAILED]["kind"], "running")
        run, _ = self.store.paths(SHARED_1)
        (run / "state.json").write_text("{not json", encoding="utf-8")
        value = cleanup.survey(self.store)
        item = {entry["id"]: entry for entry in value["items"]}[SHARED_1]
        self.assertEqual((item["kind"], item["note"]), ("unfinished", "damaged"))
        self.assertIsNone(value["imports"]["free_bytes"])
        with self.assertRaisesRegex(cleanup.CleanupError, "cannot be read"):
            cleanup.delete_free_imports(self.store, [])

    def test_a_prepared_job_made_a_moment_ago_is_not_offered(self):
        _, work = make_job(self.store, "20261209-110000-333333333333", state="prepared", old=10)
        (work / "worker.lock").unlink()         # a job never executed has no lock file yet
        item = self.items()["20261209-110000-333333333333"]
        self.assertEqual((item["kind"], item["note"]), ("running", "being created"))
        with self.assertRaisesRegex(cleanup.CleanupError, "created a few minutes ago"):
            cleanup.delete_run(self.store, "20261209-110000-333333333333")
        self.assertFalse((work / "worker.lock").exists())      # the refusal touched nothing (WSL check 02)

    def test_hard_links_count_once(self):
        folder = self.home / "links"
        folder.mkdir()
        (folder / "one").write_bytes(b"x" * 5000)
        try:
            os.link(folder / "one", folder / "two")
        except OSError as error:
            self.skipTest(f"no hard links here: {error}")
        self.assertEqual(cleanup.tree_bytes(folder), cleanup.tree_bytes(folder / "one"))


class DeleteTests(Fixture):
    def test_an_unfinished_job_goes_with_the_copy_of_reads_only_it_used(self):
        run, work = self.store.paths(FAILED)
        # a killed worker leaves its owner record; taking the lock rewrites it, so it is counted before
        (work / "active.lock").mkdir()
        (work / "active.lock" / "owner.json").write_text('{"pid": 999999, "token": "x"}', encoding="utf-8")
        expected = cleanup.tree_bytes(run) + cleanup.tree_bytes(work) + cleanup.tree_bytes(self.root / "imports" / A)
        self.assertEqual(cleanup.delete_run(self.store, FAILED), expected)
        self.assertFalse(run.exists() or work.exists() or (self.root / "imports" / A).exists())
        self.assertFalse((self.root / cleanup.TRASH).exists())
        # a copy another unfinished job still uses stays
        cleanup.delete_run(self.store, SHARED_1)
        self.assertTrue((self.root / "imports" / B).is_dir())
        cleanup.delete_run(self.store, SHARED_2)
        self.assertFalse((self.root / "imports" / B).exists())
        self.assertEqual({item["id"] for item in cleanup.survey(self.store)["items"]} & {FAILED, SHARED_1, SHARED_2}, set())

    def test_a_copy_of_reads_taken_again_after_the_job_was_made_stays(self):
        os.utime(self.root / "imports" / A)            # wsl_worker._import_input touches what it takes
        cleanup.delete_run(self.store, FAILED)
        self.assertTrue((self.root / "imports" / A).is_dir())

    def test_a_running_or_completed_job_is_never_touched(self):
        run, work = self.store.paths(FAILED)
        with exclusive_file(work / "worker.lock"):
            with self.assertRaises(JobError):
                cleanup.delete_run(self.store, FAILED)
        self.assertTrue((run / "manifest.json").is_file() and (work / "inputs" / "reads.fna").is_file())
        run, work = self.store.paths(DONE)
        with self.assertRaisesRegex(cleanup.CleanupError, "completed analysis is not deleted"):
            cleanup.delete_run(self.store, DONE)
        self.assertTrue((run / "results" / "classification.tsv").is_file() and (work / "parts").is_dir())

    def test_the_working_files_of_a_completed_job_go_and_its_job_folder_stays(self):
        run, work = self.store.paths(DONE)
        before = {path.relative_to(run).as_posix(): path.read_bytes() for path in run.rglob("*") if path.is_file()}
        expected = cleanup.tree_bytes(work / "inputs") + cleanup.tree_bytes(work / "parts")
        self.assertEqual(cleanup.delete_finished_work(self.store, DONE), expected)
        self.assertEqual(sorted(entry.name for entry in work.iterdir()), ["worker.lock"])
        after = {path.relative_to(run).as_posix(): path.read_bytes() for path in run.rglob("*") if path.is_file()}
        self.assertEqual(after, before)
        self.assertEqual(self.store.load(DONE)["state"], "completed")
        self.assertEqual(cleanup.delete_finished_work(self.store, DONE), 0)     # asked again: nothing left
        with self.assertRaisesRegex(cleanup.CleanupError, "did not complete"):
            cleanup.delete_finished_work(self.store, FAILED)
        _, work = self.store.paths(RELEASED)
        with exclusive_file(work / "worker.lock"):
            with self.assertRaises(JobError):
                cleanup.delete_finished_work(self.store, RELEASED)

    def test_leftovers_and_the_hidden_folder_of_deletions(self):
        self.assertGreater(cleanup.delete_run(self.store, LEFTOVER), 0)
        self.assertFalse((self.store.runs_root / LEFTOVER).exists())
        expected = cleanup.tree_bytes(self.store.work_root / ORPHAN)
        self.assertEqual(cleanup.delete_run(self.store, ORPHAN), expected)
        self.assertFalse((self.store.work_root / ORPHAN).exists())
        trash = self.root / cleanup.TRASH / "x-000000000000"
        trash.mkdir(parents=True)
        (trash / "left.tsv").write_bytes(b"L" * 300)
        self.assertEqual(cleanup.survey(self.store)["trash_bytes"], cleanup.tree_bytes(self.root / cleanup.TRASH))
        self.assertGreater(cleanup.delete_trash(self.store), 0)
        self.assertFalse((self.root / cleanup.TRASH).exists())
        with self.assertRaisesRegex(cleanup.CleanupError, "belongs to a job"):
            cleanup.delete_orphan_work(self.store, DONE)

    def test_free_copies_of_reads_only_when_no_other_metapool_runs(self):
        worker = [(41, [b"/usr/bin/python3", b"-m", b"metapool.runtime.wsl_worker", b"--root", b"/elsewhere"])]
        for listing in (worker, [(42, [b"python", b"-m", b"metapool.cli", b"run"])],
                        [(43, [b"python", b"-m", b"metapool.cleaner.cli"])], [(44, [b"python3", b"scripts/build_nr_euk.py"])]):
            with self.assertRaisesRegex(cleanup.CleanupError, "Another MetaPool window"):
                cleanup.delete_free_imports(self.store, listing)
        self.assertGreater(cleanup.delete_free_imports(self.store, []), 0)
        self.assertEqual(sorted(path.name for path in (self.root / "imports").iterdir()), [A, B])


class RuntimeTests(Fixture):
    def setUp(self):
        super().setUp()
        self.old = self.home / "metapool-wsl-runtime-v2"
        for name in ("runs/x", "work/x", "work/_taxonomy-cache", "imports/" + A, "databases/nr_euk", "src/metapool"):
            (self.old / name).mkdir(parents=True)
        atomic_json(self.old / "runs/x/state.json", {"state": "failed"})
        (self.old / "runs/y").mkdir()
        atomic_json(self.old / "runs/y/state.json", {"state": "completed"})
        (self.old / "work/x/parts.tsv").write_bytes(b"W" * 1000)
        (self.old / "work/x/worker.lock").write_bytes(b"\0")
        (self.old / "imports" / A / "input.gz").write_bytes(b"R" * 1000)
        (self.old / "databases/nr_euk/database.json").write_text("{}", encoding="utf-8")
        (self.old / "src/metapool/__init__.py").write_text("", encoding="utf-8")
        (self.home / "metapool-wsl-runtime-v4" / "runs").mkdir(parents=True)

    def test_other_runtimes_are_listed_with_what_keeps_them(self):
        found = {entry["number"]: entry for entry in cleanup.other_runtimes(self.root, [])}
        self.assertEqual(sorted(found), [2, 4])
        old = found[2]
        self.assertEqual((old["unfinished"], old["finished"], old["databases"], old["in_use"], old["newer"]),
                         (1, 1, ["nr_euk"], False, False))
        self.assertEqual(old["bytes"], sum(cleanup.tree_bytes(self.old / name) for name in ("runs", "work", "imports")))
        self.assertTrue(found[4]["newer"])
        worker = [(7, [b"python3", b"-m", b"metapool.runtime.wsl_worker", b"--root", os.fsencode(str(self.old)) + b"/"])]
        self.assertTrue({entry["number"]: entry for entry in cleanup.other_runtimes(self.root, worker)}[2]["in_use"])

    def test_an_older_runtime_loses_its_analyses_and_keeps_its_databases_and_programs(self):
        expected = sum(cleanup.tree_bytes(self.old / name) for name in ("runs", "work", "imports"))
        self.assertEqual(cleanup.delete_runtime_analyses(self.root, 2, []), expected)
        self.assertEqual(sorted(entry.name for entry in self.old.iterdir()), ["databases", "imports.lock", "src"])
        self.assertTrue((self.old / "databases/nr_euk/database.json").is_file())

    def test_refusals(self):
        worker = [(7, [b"python3", b"-m", b"metapool.runtime.wsl_worker", b"--root", os.fsencode(str(self.old))])]
        own_worker = [(8, [b"python3", b"-m", b"metapool.runtime.wsl_worker", b"--root", os.fsencode(str(self.root))])]
        cases = ((3, [], "the window uses"), (4, [], "is newer"), (9, [], "There is no runtime"),
                 (2, worker, "connected to metapool-wsl-runtime-v2"),
                 (2, [(9, [b"python", b"-m", b"metapool.cli", b"run"])], "Another MetaPool window"))
        for number, listing, message in cases:
            with self.subTest(number=number, message=message):
                with self.assertRaisesRegex(cleanup.CleanupError, message):
                    cleanup.delete_runtime_analyses(self.root, number, listing)
        self.assertTrue((self.old / "runs/x/state.json").is_file())
        # this window's own worker does not keep another runtime
        self.assertGreater(cleanup.delete_runtime_analyses(self.root, 2, own_worker), 0)


class RefusalTests(Fixture):
    """What must be refused, or reported, whatever the files on the disk look like."""

    def files(self, *folders):
        return {path.relative_to(self.home).as_posix(): path.read_bytes() for folder in folders
                for path in folder.rglob("*") if path.is_file()}

    def test_a_link_in_place_of_a_job_is_refused(self):
        run, work = self.store.paths(FAILED)
        alias = self.store.runs_root / "20261201-100000-a1a5a1a5a1a5"
        try:
            os.symlink(run, alias, target_is_directory=True)
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"no symbolic links here: {error}")        # the WSL check covers it
        before = self.files(run, work)
        for request in (lambda: cleanup.delete_run(self.store, alias.name),
                        lambda: cleanup.delete_finished_work(self.store, alias.name)):
            with self.assertRaisesRegex(cleanup.CleanupError, "is a link or not a folder"):
                request()
        self.assertEqual(self.files(run, work), before)
        self.assertNotIn(alias.name, self.items())                      # nor is it ever listed

    def test_a_link_in_place_of_a_lock_or_of_the_imports_is_refused(self):
        """What a link points at was not made here: its files are nobody's to unlink or delete."""
        work = self.store.work_root / "20261201-110000-b2b5b2b5b2b5"
        work.mkdir()
        elsewhere = self.store.project_root / "elsewhere"
        (elsewhere / "owner.json").parent.mkdir(parents=True, exist_ok=True)
        (elsewhere / "owner.json").write_text("theirs", encoding="utf-8")
        try:
            os.symlink(elsewhere, work / "active.lock", target_is_directory=True)
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"no symbolic links here: {error}")        # the WSL check covers it
        with self.assertRaisesRegex(cleanup.CleanupError, "is a link or not a folder"):
            cleanup.delete_orphan_work(self.store, work.name)
        self.assertTrue((elsewhere / "owner.json").is_file())
        imports, theirs = self.store.project_root / "imports", self.store.project_root / "theirs"
        (theirs / ("a" * 64)).mkdir(parents=True)
        (theirs / ("a" * 64) / "reads.fq").write_text("theirs", encoding="utf-8")
        if imports.is_dir():
            shutil.rmtree(imports)
        os.symlink(theirs, imports, target_is_directory=True)
        self.assertEqual(cleanup.delete_free_imports(self.store, []), 0)
        self.assertTrue((theirs / ("a" * 64) / "reads.fq").is_file())
        self.assertEqual([item for item in self.items() if "a" * 64 in item], [])

    def test_a_job_whose_folder_says_it_completed_is_never_deleted_whole(self):
        run, work = self.store.paths(SHARED_1)
        (run / "results").mkdir()
        (run / "results" / "completion.json").write_text("{}", encoding="utf-8")   # its state says «cancelled»
        item = self.items()[SHARED_1]
        self.assertEqual((item["kind"], item["note"]), ("kept", "has results"))
        before = self.files(run, work)
        with self.assertRaisesRegex(cleanup.CleanupError, "completed analysis is not deleted"):
            cleanup.delete_run(self.store, SHARED_1)
        self.assertEqual(self.files(run, work), before)
        # a damaged state with a release record, and a job folder without its configuration with a certificate
        run, _ = self.store.paths(SHARED_2)
        (run / "state.json").write_text("{not json", encoding="utf-8")
        (run / "release.json").write_text("{}", encoding="utf-8")
        leftover = self.store.runs_root / LEFTOVER
        (leftover / "results").mkdir()
        (leftover / "results" / "completion.json").write_text("{}", encoding="utf-8")
        age(leftover, 2 * HOUR)                 # not a job folder being made now
        items = self.items()
        for run_id in (SHARED_2, LEFTOVER):
            with self.subTest(run_id=run_id):
                self.assertEqual((items[run_id]["kind"], items[run_id]["note"]), ("kept", "has results"))
                with self.assertRaisesRegex(cleanup.CleanupError, "completed analysis is not deleted"):
                    cleanup.delete_run(self.store, run_id)

    def test_a_deletion_that_fails_on_the_way_puts_everything_back(self):
        run, work = self.store.paths(FAILED)
        before = self.files(run, work, self.root / "imports")
        real, calls = os.rename, []

        def flaky(source, target):
            calls.append(source)
            if len(calls) == 3:                 # the job folder and one work entry have moved
                raise OSError(13, "Permission denied", str(source))
            return real(source, target)

        with patch("metapool.runtime.cleanup.os.rename", flaky):
            with self.assertRaisesRegex(cleanup.CleanupError, "Nothing was deleted: .*Permission denied"):
                cleanup.delete_run(self.store, FAILED)
        self.assertEqual(self.files(run, work, self.root / "imports"), before)
        self.assertFalse((self.root / cleanup.TRASH).exists())
        self.assertEqual(self.items()[FAILED]["kind"], "unfinished")

    def test_a_deletion_cut_short_says_what_it_freed_and_the_rest_waits(self):
        run, work = self.store.paths(FAILED)
        total = cleanup.tree_bytes(run) + cleanup.tree_bytes(work)

        def stops(path, *args, **kwargs):
            files = sorted(item for item in Path(path).rglob("*") if item.is_file())
            files[0].unlink()                   # one file goes, then the disk says no
            raise OSError(13, "Permission denied", str(files[1]))

        with patch("metapool.runtime.cleanup.shutil.rmtree", stops):
            with self.assertRaises(cleanup.PartialDeletion) as caught:
                cleanup.delete_run(self.store, FAILED)
        self.assertIn("not all of it was deleted", str(caught.exception))
        self.assertTrue(0 < caught.exception.freed < total)
        self.assertNotIn(FAILED, self.items())                          # gone from the list
        self.assertTrue((self.root / "imports" / A).is_dir())           # its copy waits (offered as free)
        value = cleanup.survey(self.store)
        self.assertGreater(value["trash_bytes"], 0)
        self.assertEqual(cleanup.delete_trash(self.store), value["trash_bytes"])
        self.assertFalse((self.root / cleanup.TRASH).exists())

    def test_a_deletion_counts_a_file_once_every_link_to_it_is_gone(self):
        run, work = self.store.paths(FAILED)
        outside = self.home / "kept-elsewhere.bin"
        try:
            os.link(work / "inputs" / "reads.fna", outside)                              # it stays
            os.link(self.root / "imports" / A / "input.gz", work / "inputs" / "copy.gz")  # its own copy of reads
        except OSError as error:
            self.skipTest(f"no hard links here: {error}")

        def held(path):
            return cleanup.held(os.lstat(path))

        expected = (cleanup.tree_bytes(run) + cleanup.tree_bytes(work) + cleanup.tree_bytes(self.root / "imports" / A)
                    - held(outside) - held(work / "inputs" / "copy.gz"))
        self.assertEqual(cleanup.delete_run(self.store, FAILED), expected)
        self.assertTrue(outside.is_file())
        self.assertFalse((self.root / "imports" / A).exists())

    def test_copies_of_reads_stay_while_a_create_takes_one(self):
        from metapool.runtime.store import imports_lock
        with imports_lock(self.root, exclusive=True) as taken:          # held by a create in another process
            self.assertTrue(taken)
            self.assertGreater(cleanup.delete_run(self.store, FAILED), 0)
            self.assertTrue((self.root / "imports" / A).is_dir())       # the job went, its copy stays
            with self.assertRaisesRegex(cleanup.CleanupError, "being taken for a new analysis"):
                cleanup.delete_free_imports(self.store, [])
        self.assertGreater(cleanup.survey(self.store)["imports"]["free_bytes"], 0)
        self.assertGreater(cleanup.delete_free_imports(self.store, []), 0)
        self.assertFalse((self.root / "imports" / A).exists())

    def test_the_command_line_however_it_was_started(self):
        launcher = self.home / "venv" / "bin" / "metapool"
        launcher.parent.mkdir(parents=True)
        launcher.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        found = [(1, [b"/usr/bin/python3", os.fsencode(str(launcher)), b"run"]),       # console script
                 (2, [b"/bin/bash", b"/opt/MetaPool/scripts/metapool", b"run"]),       # scripts/metapool
                 (3, [b"metapool", b"resume"]),
                 (4, [b"/venv/bin/python", b"/venv/bin/metacleaner", b"clean"]),
                 (5, [b"python", b"-m", b"metapool.cli", b"run"]),
                 (8, [b"/x/launch-python", b"-B", b"-m", b"metapool.genus.cli", b"run"])]
        home = self.home / "metapool"            # a folder of that name is no program
        home.mkdir()
        others = [(6, [b"du", os.fsencode(str(home))]), (7, [b"less", b"notes", os.fsencode(str(launcher))])]
        self.assertEqual(cleanup.metapool_processes(found + others), [1, 2, 3, 4, 5, 8])

    def test_the_programs_of_another_account_do_not_count_on_linux_itself(self):
        proc = self.home / "proc"
        (proc / "4242").mkdir(parents=True)
        (proc / "4242" / "cmdline").write_bytes(b"kaiju-mkbwt\0-n\0004\0")
        user = (proc / "4242").stat().st_uid
        for asked, seen in ((None, [4242]), (user, [4242]), (user + 1, [])):
            self.assertEqual(cleanup.builders(cleanup.processes(asked, proc)), seen)

    def test_an_older_runtime_with_a_running_job_is_refused(self):
        old = self.home / "metapool-wsl-runtime-v2"
        (old / "runs" / "x").mkdir(parents=True)
        (old / "work" / "x").mkdir(parents=True)
        (old / "work" / "x" / "worker.lock").write_bytes(b"\0")
        (old / "work" / "x" / "parts.tsv").write_bytes(b"W" * 1000)
        before = self.files(old)
        with exclusive_file(old / "work" / "x" / "worker.lock"):         # run by any program at all
            with self.assertRaisesRegex(cleanup.CleanupError, "An analysis is running in metapool-wsl-runtime-v2"):
                cleanup.delete_runtime_analyses(self.root, 2, [])
        self.assertEqual(self.files(old), before)
        self.assertGreater(cleanup.delete_runtime_analyses(self.root, 2, []), 0)
        self.assertFalse((old / "work").exists())

    def test_no_analysis_of_an_older_runtime_begins_while_they_are_deleted(self):
        """Looked at, found idle, and moved away a moment later: one resumed in between lost its folder."""
        old, stage, begun = self.home / "metapool-wsl-runtime-v2", cleanup._stage, []
        for run in ("x", "y"):
            (old / "runs" / run).mkdir(parents=True)
            (old / "work" / run).mkdir(parents=True)
            (old / "work" / run / "worker.lock").write_bytes(b"\0")
        for name in ("runs/new", "work/new", "work/_taxonomy-cache"):       # made and never begun: it has no lock yet
            (old / name).mkdir()

        def staged(holder, moves):
            for run in ("x", "y"):                      # `metapool resume` in this very moment
                begun.append(cleanup.file_lock_busy(old / "work" / run / "worker.lock"))
            if os.name != "nt":
                self.assertTrue(cleanup.file_lock_busy(old / "work" / "new" / "worker.lock"))
                self.assertFalse((old / "work" / "_taxonomy-cache" / "worker.lock").exists())
            with cleanup.imports_lock(old, exclusive=True) as taken:        # and an analysis being made
                begun.append(not taken)
            stage(holder, moves)
        with patch.object(cleanup, "_stage", staged):
            cleanup.delete_runtime_analyses(self.root, 2, [])
        self.assertEqual(begun, [os.name != "nt"] * 2 + [True])
        self.assertFalse((old / "work").exists())
        # one is being made there now: refused, and nothing is touched
        (old / "runs" / "z").mkdir(parents=True)
        with cleanup.imports_lock(old, exclusive=False):
            with self.assertRaisesRegex(cleanup.CleanupError, "An analysis is running in metapool-wsl-runtime-v2"):
                cleanup.delete_runtime_analyses(self.root, 2, [])
        self.assertTrue((old / "runs" / "z").is_dir())


class WorkerTests(Fixture):
    def setUp(self):
        super().setUp()
        runtime = SimpleNamespace(root=PurePosixPath("/home/metapool/metapool-wsl-runtime-v3"), registry=None,
                                  execution_context={}, data={"runtime_id": "runtime-v3", "windows_project_mount": "/mnt/g/MetaPool"},
                                  fingerprint="1" * 64, manifest_hash="2" * 64, verify=lambda: None)
        self.service = WorkerService(runtime, controller_factory=lambda *a, **k: SimpleNamespace(store=self.store))
        alone = patch.object(cleanup, "processes", return_value=[])      # on Linux a window may be open while the tests run
        alone.start()
        self.addCleanup(alone.stop)

    def test_survey_is_bounded_and_says_the_disk(self):
        value = self.service.dispatch("cleanup_survey", {"task_id": "f" * 32})
        self.assertEqual(value["runtime_number"], 3)
        self.assertEqual(value["more"], 0)
        self.assertEqual(set(value["disk"]), {"drive", "windows_free", "writable", "linux_free", "linux_used",
                                              "disk_file", "disk_bytes", "compactable"})
        self.assertIn(FAILED, {item["id"] for item in value["items"]})
        measured = len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        with patch.object(wsl_worker, "MAX_SURVEY_BYTES", measured - 200):
            trimmed = self.service.dispatch("cleanup_survey", {})
        self.assertGreater(trimmed["more"], 0)
        self.assertEqual(len(trimmed["items"]) + trimmed["more"], len(value["items"]))
        self.assertEqual(trimmed["items"], value["items"][:len(trimmed["items"])])      # the newest stay
        with self.assertRaises(WorkerError):
            self.service.dispatch("cleanup_survey", {"extra": 1})

    def test_each_item_is_deleted_or_refused_on_its_own(self):
        self.service._history_listing = (0, ["stale"])
        answer = self.service.dispatch("cleanup", {"runs": [FAILED, DONE], "finished": [DONE], "imports": True,
                                                   "trash": False, "runtimes": [3], "task_id": "f" * 32})
        self.assertEqual([item["item"] for item in answer["done"]], [FAILED, DONE, "imports"])
        refused = {item["item"]: item["error"] for item in answer["failed"]}
        self.assertIn("completed analysis is not deleted", refused[DONE])
        self.assertIn("the window uses", refused["runtime-v3"])
        self.assertEqual(answer["freed_bytes"], sum(item["freed_bytes"] for item in answer["done"]))
        self.assertFalse(answer["stopped"])
        self.assertIsNone(self.service._history_listing)
        self.assertFalse(self.store.paths(FAILED)[0].exists())
        self.assertTrue((self.store.paths(DONE)[0] / "results" / "classification.tsv").is_file())

    def test_a_stop_keeps_the_rest_and_malformed_requests_are_refused(self):
        self.service.operation_cancel_event = threading.Event()
        self.service.operation_cancel_event.set()
        answer = self.service.dispatch("cleanup", {"runs": [FAILED]})
        self.assertEqual((answer["done"], answer["stopped"]), ([], True))
        self.assertTrue(self.store.paths(FAILED)[0].exists())
        self.service.operation_cancel_event = None
        for request in ({"runs": FAILED}, {"runs": ["../x"]}, {"runtimes": [-1]}, {"runtimes": ["2"]},
                        {"imports": "yes"}, {"unknown": []}):
            with self.subTest(request=request):
                with self.assertRaises((WorkerError, JobError, ValueError)):
                    self.service.dispatch("cleanup", request)

    def test_hello_offers_cleanup(self):
        self.assertIn("cleanup", wsl_worker.THREADED_OPERATIONS)
        self.assertIn("cleanup_survey", wsl_worker.THREADED_OPERATIONS)

    def test_a_deletion_cut_short_is_reported_as_freed_and_not_finished(self):
        def stops(path, *args, **kwargs):
            files = sorted(item for item in Path(path).rglob("*") if item.is_file())
            files[0].unlink()
            raise OSError(13, "Permission denied", str(files[1]))

        with patch("metapool.runtime.cleanup.shutil.rmtree", stops):
            answer = self.service.dispatch("cleanup", {"runs": [FAILED]})
        self.assertEqual([item["item"] for item in answer["done"]], [FAILED])
        self.assertGreater(answer["done"][0]["freed_bytes"], 0)
        self.assertEqual(answer["freed_bytes"], answer["done"][0]["freed_bytes"])
        self.assertIn("not all of it was deleted", answer["failed"][0]["error"])

    def test_a_create_holds_the_lock_for_copies_of_reads_until_its_job_is_made(self):
        from metapool.runtime.store import imports_lock

        def free():
            with imports_lock(self.root, exclusive=True) as taken:
                return taken

        seen = []
        controller = SimpleNamespace(store=self.store, load=self.store.load,
                                     create=lambda spec, **options: seen.append(("create", free())) or FAILED,
                                     preflight=lambda spec, **options: seen.append(("preflight", free())) or {})
        runtime = SimpleNamespace(root=self.root, registry=None, execution_context={}, data={"runtime_id": "runtime-v3"},
                                  fingerprint="1" * 64, manifest_hash="2" * 64, verify=lambda: None)
        service = WorkerService(runtime, controller_factory=lambda *a, **k: controller)

        def spec(raw, check=None):
            seen.append(("copies", free()))
            return SimpleNamespace(), {"input1": {}}

        with patch.object(service, "_spec", spec):
            service.dispatch("preflight", {"spec": {}})
            service.dispatch("create", {"spec": {}})
        # taken while the copies are made and until the job naming them is published, by nobody else
        self.assertEqual(seen, [("copies", False), ("preflight", False), ("copies", False), ("create", False)])
        self.assertTrue(free())                                         # and let go afterwards
        # the worker's own sweep keeps every copy while a create holds the lock
        for name in (A, B, D):
            age(self.root / "imports" / name, 3 * 86400)
        with imports_lock(self.root, exclusive=True):
            self.assertEqual(service.sweep_imports(), [])
        self.assertEqual(sorted(service.sweep_imports()), [D])           # only DONE (completed) used it


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        config = {"schema_version": 1, "distribution": "Test distro", "user": "root", "linux_root": "/root/test-runtime",
                  "python": "/usr/bin/python3", "worker_module": "metapool.runtime.wsl_worker", "runtime_id": "test-runtime",
                  "runtime_fingerprint": "1" * 64, "worker_manifest_sha256": "2" * 64}
        (self.root / "wsl-worker.json").write_text(json.dumps(config), encoding="utf-8")
        self.client = WslJobController(self.root)
        self.client._transport = SimpleNamespace(error=None)
        self.client._hello = {"capabilities": ["cancellable_requests_v1", "cleanup_v1"]}
        self.survey = {"items": [{"id": FAILED, "kind": "unfinished", "bytes": 10}], "runtimes": [
            {"number": 2, "bytes": 5, "in_use": False}], "imports": {"bytes": 3, "count": 1, "free_bytes": None},
            "disk": {}, "more": 0, "trash_bytes": None}

    def tearDown(self):
        self.temporary.cleanup()

    def test_an_older_runtime_says_to_update(self):
        self.client._hello = {"capabilities": ["cancellable_requests_v1"]}
        with patch.object(self.client, "_rpc", side_effect=AssertionError("nothing is asked")):
            for call in (self.client.cleanup_survey, lambda: self.client.cleanup(runs=[FAILED])):
                with self.assertRaisesRegex(WslClientError, "update MetaPool"):
                    call()
        self.assertIn("«Debug…»", CLEANUP_UNSUPPORTED)

    def test_a_stopped_request_says_what_was_stopped(self):
        """«Request was cancelled», in English in every language, was all that the window had to show."""
        stopped = ProcessCancelled("Request was cancelled")
        with patch.object(self.client, "_rpc", side_effect=stopped):
            for operation, words in (("create", "Input preparation stopped"), ("preflight", "Input preparation stopped"),
                                     ("export_results", "Result transfer stopped"), ("cleanup_survey", "Request was cancelled")):
                self.client._cancel_requested.set()
                with self.assertRaisesRegex(ProcessCancelled, words):
                    self.client._long_rpc(operation, {})
            self.client._cancel_requested.clear()           # stopped by nobody here: as Linux says it
            with self.assertRaisesRegex(ProcessCancelled, "Request was cancelled"):
                self.client._long_rpc("create", {})

    def test_the_survey_is_checked(self):
        with patch.object(self.client, "_rpc", return_value=self.survey) as rpc:
            self.assertEqual(self.client.cleanup_survey(), self.survey)
        self.assertEqual(rpc.call_args.args[0], "cleanup_survey")
        for broken in ({**self.survey, "items": [{"id": "../x", "kind": "unfinished", "bytes": 1}]},
                       {**self.survey, "items": [{"id": FAILED, "kind": "everything", "bytes": 1}]},
                       {**self.survey, "items": [{"id": FAILED, "kind": "unfinished", "bytes": -1}]},
                       {**self.survey, "more": None}, {**self.survey, "runtimes": [{"number": 2}]}):
            with self.subTest(broken=broken):
                with patch.object(self.client, "_rpc", return_value=broken):
                    with self.assertRaises(WslClientError):
                        self.client.cleanup_survey()

    def test_deleted_jobs_leave_the_job_list(self):
        self.client._records = {FAILED: {"run_id": FAILED}, DONE: {"run_id": DONE}}
        answer = {"freed_bytes": 10, "done": [{"item": FAILED, "freed_bytes": 10}],
                  "failed": [{"item": DONE, "error": "refused"}], "stopped": False, "disk": {}}
        with patch.object(self.client, "_rpc", return_value=answer) as rpc:
            self.assertEqual(self.client.cleanup(runs=[FAILED, DONE], finished=[DONE], runtimes=[2], imports=True), answer)
        operation, arguments = rpc.call_args.args[:2]
        self.assertEqual(operation, "cleanup")
        self.assertEqual({key: value for key, value in arguments.items() if key != "task_id"},
                         {"runs": [FAILED, DONE], "finished": [DONE], "runtimes": [2], "imports": True, "trash": False})
        self.assertEqual(list(self.client._records), [DONE])
        with patch.object(self.client, "_rpc", side_effect=AssertionError("nothing is asked")):
            for bad in ({"runs": ["../x"]}, {"runtimes": [-2]}, {"runtimes": ["2"]}):
                with self.assertRaises((WslClientError, ValueError)):
                    self.client.cleanup(**bad)

    def test_the_answers_are_checked_field_by_field(self):
        # a field the window draws or adds up that is not what it should be refuses the answer
        surveys = ({**self.survey, "disk": {"disk_bytes": "12"}},
                   {**self.survey, "disk": {"compactable": -1}},
                   {**self.survey, "items": [{"id": FAILED, "kind": "unfinished", "bytes": 1, "spec": "mem"}]},
                   {**self.survey, "items": [{"id": FAILED, "kind": "unfinished", "bytes": 1, "error": 5}]},
                   {**self.survey, "items": [{"id": FAILED, "kind": "unfinished", "bytes": 1},
                                             {"id": FAILED, "kind": "leftover", "bytes": 2}]},
                   {**self.survey, "runtimes": [{"number": 2, "bytes": 5, "in_use": False, "databases": [7]}]},
                   {**self.survey, "imports": {"bytes": 3, "count": 1, "free_bytes": "2"}})
        for broken in surveys:
            with self.subTest(broken=broken):
                with patch.object(self.client, "_rpc", return_value=broken):
                    with self.assertRaises(WslClientError):
                        self.client.cleanup_survey()
        good = {"freed_bytes": 10, "done": [{"item": FAILED, "freed_bytes": 10}], "failed": [], "stopped": False,
                "disk": {}}
        answers = ({**good, "freed_bytes": -10, "done": [{"item": FAILED, "freed_bytes": -10}]},
                   {**good, "done": [{"item": FAILED}]},
                   {**good, "done": [{"item": DONE, "freed_bytes": 10}]},                 # not asked for
                   {**good, "failed": [{"item": "runtime-v9", "error": "x"}]},             # not asked for
                   {**good, "freed_bytes": 11},                                            # does not add up
                   {**good, "failed": [{"item": FAILED}]},
                   {**good, "disk": {"windows_free": "3"}})
        for broken in answers:
            with self.subTest(broken=broken):
                with patch.object(self.client, "_rpc", return_value=broken):
                    with self.assertRaises(WslClientError):
                        self.client.cleanup(runs=[FAILED])
        # a job deleted in part is in both lists: allowed
        partial = {**good, "failed": [{"item": FAILED, "error": "Moved to «Deletions cut short», but not all"}]}
        with patch.object(self.client, "_rpc", return_value=partial):
            self.assertEqual(self.client.cleanup(runs=[FAILED])["failed"], partial["failed"])

    def test_a_large_deletion_goes_in_parts(self):
        # a group may hold more jobs than one request to the worker takes
        runs = [f"20261201-100000-{number:012d}" for number in range(1200)]
        asked = []

        def answer(operation, arguments, timeout=None):
            asked.append(arguments)
            done = [{"item": run_id, "freed_bytes": 1} for run_id in arguments["runs"] + arguments["finished"]]
            done += [{"item": "imports", "freed_bytes": 5}] if arguments["imports"] else []
            return {"freed_bytes": len(done) - 1 + 5 if arguments["imports"] else len(done), "done": done,
                    "failed": [], "stopped": False, "disk": {"linux_free": len(asked)}}

        with patch.object(self.client, "_rpc", side_effect=answer):
            total = self.client.cleanup(runs=runs, finished=[DONE], runtimes=[2], imports=True)
        self.assertEqual([len(request["runs"]) + len(request["finished"]) for request in asked], [500, 500, 201])
        self.assertEqual([request["runtimes"] for request in asked], [[], [], [2]])
        self.assertEqual([request["imports"] for request in asked], [False, False, True])
        self.assertEqual(total["freed_bytes"], 1201 + 5)
        self.assertEqual(len(total["done"]), 1202)
        self.assertEqual(total["disk"], {"linux_free": 3})
        # a Stop between two parts keeps the rest
        asked.clear()

        def stop_after_first(operation, arguments, timeout=None):
            self.client._cancel_requested.set()
            return answer(operation, arguments)

        with patch.object(self.client, "_rpc", side_effect=stop_after_first):
            total = self.client.cleanup(runs=runs)
        self.assertEqual((len(asked), total["stopped"], len(total["done"])), (1, True, 500))


if __name__ == "__main__":
    unittest.main()
