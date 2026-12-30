"""An analysis in turns frees the Linux disk of a finished turn (wsl_worker.release_run).

Nothing may be deleted until the window's copy has been read again from Linux and found equal to
the job's completion certificate, file by file; a stopped release finishes when asked again; a
released job stays completed, opens from the window's copy, and is never exported again."""
import hashlib
import json
from pathlib import Path, PurePosixPath
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from metapool.engines.kaiju.registry import sha256_file
from metapool.platform.wsl_client import COMMIT, REQUIRED_RESULTS
from metapool.runtime.store import RunStore, atomic_json
from metapool.runtime.wsl_worker import (RELEASED_MESSAGE, WorkerError, WorkerService, export_cache_marker)

NONCE = "a" * 64
CHANNEL_NONCE = "d" * 64
LINUX_ROOT = "/home/metapool/metapool-wsl-runtime-v6"
MAPPED_CACHE = "/mnt/g/MetaPool/work/wsl-client/runtime-v6"
RUN = "20261208-120000-abcdef012345"
OTHER = "20261208-130000-0123456789ab"
CONTEXT = {"backend": "wsl-linux-v1", "runtime_id": "runtime-v6", "fingerprint": "1" * 64,
           "worker_manifest_sha256": "2" * 64}


def registration():
    value = {"cache_root": MAPPED_CACHE, "nonce": NONCE, "channel_nonce": CHANNEL_NONCE, "runtime_id": "runtime-v6",
             "runtime_fingerprint": "1" * 64, "worker_manifest_sha256": "2" * 64, "linux_root": LINUX_ROOT}
    value["marker_sha256"] = hashlib.sha256(export_cache_marker(value)).hexdigest()
    return value


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        base = Path(self.temporary.name).resolve()
        self.linux = base / "linux"
        self.cache = base / "G/MetaPool/work/wsl-client/runtime-v6"
        self.cache.mkdir(parents=True)
        arguments = registration()
        (self.cache / (".metapool-export-session-" + NONCE + ".json")).write_bytes(export_cache_marker(arguments))
        runtime = SimpleNamespace(root=PurePosixPath(LINUX_ROOT), registry=None, execution_context={},
                                  data={"runtime_id": "runtime-v6", "windows_project_mount": "/mnt/g/MetaPool"},
                                  fingerprint="1" * 64, manifest_hash="2" * 64, verify=lambda: None)
        self.store = RunStore(self.linux)
        self.service = WorkerService(runtime, controller_factory=lambda *a, **k: SimpleNamespace(store=self.store))
        self.service.root = PurePosixPath(LINUX_ROOT)       # POSIX spelling, as in Linux
        self.service._export_channel_nonce = CHANNEL_NONCE
        self.mapper = patch("metapool.runtime.wsl_worker.mapped_local_directory",
                            side_effect=lambda value: self.cache if value == MAPPED_CACHE else base / "outside")
        self.mapper.start()
        self.service.dispatch("register_export_cache", arguments)
        self.imported = self.linux / "imports" / ("e" * 64)
        self.bundle = self.job(RUN, self.imported, completed=True)

    def tearDown(self):
        self.mapper.stop()
        self.temporary.cleanup()

    def job(self, run_id, imported, *, completed):
        """A job as the worker leaves it, and (completed) the window's verified copy of its results."""
        run, work = self.store.paths(run_id)
        imported.mkdir(parents=True, exist_ok=True)
        (imported / "input.gz").write_bytes(b"reads")
        native = PurePosixPath(LINUX_ROOT) / "runs" / run_id / "results"
        manifest = {"schema_version": 1, "run_id": run_id, "spec": {"mode": "greedy_replay"},
                    "engine": {"upstream_commit": COMMIT}, "execution_context": CONTEXT,
                    "inputs": {"input1": {"path": str(imported / "input.gz"), "sha256": "0" * 64, "size_bytes": 5}}}
        atomic_json(run / "manifest.json", manifest)
        atomic_json(run / "manifest.sha256.json", {"sha256": sha256_file(run / "manifest.json")})
        (run / "logs").mkdir()
        (run / "logs" / "kaiju.log").write_text("log\n", encoding="utf-8")
        (run / "commands.jsonl").write_text("{}\n", encoding="utf-8")
        work.mkdir(parents=True)
        (work / "worker.lock").write_bytes(b"\0")
        (work / "reads1.fna").write_bytes(b">mp000000000001\nACGT\n" * 100)
        (work / "greedy-chunks").mkdir()
        (work / "greedy-chunks" / "chunk.tsv").write_bytes(b"x" * 1000)
        if not completed:
            atomic_json(run / "state.json", {"run_id": run_id, "state": "running"})
            return None
        results = run / "results"
        files = {}
        for name in sorted(REQUIRED_RESULTS - {"summary.json", "report/summary.json"}):
            (results / name).parent.mkdir(parents=True, exist_ok=True)
            (results / name).write_bytes(f"{name} of {run_id}\n".encode())
        atomic_json(results / "summary.json", {"run_id": run_id})
        atomic_json(results / "report/summary.json", {"result_sha256": sha256_file(results / "classification.tsv"),
                                                       "metadata_sha256": sha256_file(results / "reads.jsonl")})
        for path in sorted(results.rglob("*")):
            if path.is_file():
                name = path.relative_to(results).as_posix()
                files[name] = {"path": str(native / name), "sha256": sha256_file(path), "size_bytes": path.stat().st_size}
        atomic_json(results / "completion.json", {"schema_version": 1, "files": files,
                                                   "manifest_sha256": sha256_file(run / "manifest.json")})
        state = {"run_id": run_id, "state": "completed", "result_path": str(native / "classification.tsv")}
        atomic_json(run / "state.json", state)
        # the window's copy, as export_results and the window publish it
        bundle = self.cache / run_id
        inventory = {}
        for name in ("manifest.json", "state.json"):
            (bundle / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(run / name, bundle / name)
        for path in sorted(results.rglob("*")):
            if path.is_file():
                target = bundle / "results" / path.relative_to(results)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
        for path in sorted(bundle.rglob("*")):
            if path.is_file():
                inventory[path.relative_to(bundle).as_posix()] = {"sha256": sha256_file(path),
                                                                   "size_bytes": path.stat().st_size}
        atomic_json(bundle / "export-receipt.json", {
            "schema_version": 1, "run_id": run_id, "runtime_id": "runtime-v6", "inventory": inventory,
            "completion_sha256": inventory["results/completion.json"]["sha256"],
            "manifest_sha256": inventory["manifest.json"]["sha256"], "state": state,
            "classification_path": str(native / "classification.tsv")})
        return bundle

    def release(self, run_id=RUN):
        return self.service.dispatch("release_run", {"run_id": run_id})

    def untouched(self, run_id=RUN):
        run, work = self.store.paths(run_id)
        self.assertFalse((run / "release.json").exists())
        self.assertTrue((run / "results" / "classification.tsv").is_file())
        self.assertTrue((work / "reads1.fna").is_file())
        self.assertTrue(self.imported.is_dir())

    def test_a_verified_copy_lets_the_linux_disk_go_and_the_job_stays_completed(self):
        run, work = self.store.paths(RUN)
        answer = self.release()
        self.assertTrue(answer["released"])
        self.assertGreater(answer["freed_bytes"], 1000)
        self.assertEqual([path.name for path in (run / "results").iterdir()], ["completion.json"])
        self.assertEqual(sorted(path.name for path in work.iterdir()), ["worker.lock"])   # the lock stays
        self.assertFalse(self.imported.exists())
        for kept in ("manifest.json", "manifest.sha256.json", "state.json", "commands.jsonl", "logs/kaiju.log"):
            self.assertTrue((run / kept).is_file(), kept)
        state = self.store.load(RUN)
        self.assertEqual((state["state"], state["released"]), ("completed", True))
        record = json.loads((run / "release.json").read_text(encoding="utf-8"))
        self.assertEqual(record["state"], "released")
        self.assertTrue(self.bundle.joinpath("results/classification.tsv").is_file())   # the window's copy stays
        # asked again (the answer was lost): the same answer, nothing read or deleted again
        with patch("metapool.platform.wsl_client.verify_result_bundle", side_effect=AssertionError):
            self.assertEqual(self.release(), answer)
        # never exported from Linux again: the window opens its own copy
        self.service.controller.load = self.store.load
        with self.assertRaises(WorkerError) as refused:
            self.service.completed_inventory(RUN)
        self.assertEqual(str(refused.exception), RELEASED_MESSAGE)

    def test_a_copy_that_differs_in_one_byte_deletes_nothing(self):
        target = self.bundle / "results" / "classification.tsv"
        data = bytearray(target.read_bytes())
        data[0] ^= 1                                     # same size, other bytes
        target.write_bytes(bytes(data))
        with self.assertRaisesRegex(Exception, "Transferred artifact changed"):
            self.release()
        self.untouched()

    def test_a_copy_with_a_file_missing_or_too_many_deletes_nothing(self):
        (self.bundle / "results" / "report" / "taxa.tsv").unlink()
        with self.assertRaisesRegex(Exception, "coverage"):
            self.release()
        self.untouched()
        shutil.rmtree(self.bundle)
        self.bundle = self.job(RUN.replace("1200", "1201"), self.imported, completed=True)   # a fresh pair
        (self.bundle / "results" / "extra.txt").write_bytes(b"x")
        with self.assertRaisesRegex(Exception, "coverage"):
            self.release(RUN.replace("1200", "1201"))

    def test_a_copy_of_another_job_or_no_copy_deletes_nothing(self):
        with self.assertRaisesRegex(WorkerError, "missing; nothing was deleted"):
            self.release_of_missing()
        # the copy is consistent in itself but of another configuration than this job's
        run, _ = self.store.paths(RUN)
        manifest = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
        atomic_json(run / "manifest.json", dict(manifest, note="changed"))
        atomic_json(run / "manifest.sha256.json", {"sha256": sha256_file(run / "manifest.json")})
        with self.assertRaisesRegex(WorkerError, "another job"):
            self.release()
        self.untouched()

    def release_of_missing(self):
        shutil.move(str(self.bundle), str(self.bundle) + ".moved")
        try:
            return self.release()
        finally:
            shutil.move(str(self.bundle) + ".moved", str(self.bundle))

    def test_only_a_completed_job_and_only_with_the_windows_cache(self):
        self.job(OTHER, self.linux / "imports" / ("f" * 64), completed=False)
        with self.assertRaisesRegex(WorkerError, "Only a completed analysis"):
            self.release(OTHER)
        self.service._export_registration = None
        with self.assertRaisesRegex(WorkerError, "registered result cache"):
            self.release()
        self.untouched()

    def test_an_import_an_unfinished_job_still_needs_is_kept(self):
        self.job(OTHER, self.imported, completed=False)            # the same input, its job not finished
        self.release()
        self.assertTrue((self.imported / "input.gz").is_file())

    def test_a_stopped_release_is_finished_when_asked_again(self):
        run, work = self.store.paths(RUN)
        real = WorkerService._release_files
        calls = []

        def interrupted(service, *arguments):
            calls.append(1)
            if len(calls) == 1:
                (run / "results" / "classification.tsv").unlink()   # a part, then the process dies
                raise KeyboardInterrupt
            return real(service, *arguments)

        with patch.object(WorkerService, "_release_files", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self.release()
            self.assertEqual(json.loads((run / "release.json").read_text(encoding="utf-8"))["state"], "releasing")
            # meanwhile the job opens from the window's copy and is not exported from Linux
            self.service.controller.load = self.store.load
            with self.assertRaisesRegex(WorkerError, "deleted from Linux"):
                self.service.completed_inventory(RUN)
            self.assertTrue(self.release()["released"])
        self.assertEqual([path.name for path in (run / "results").iterdir()], ["completion.json"])
        self.assertEqual(sorted(path.name for path in work.iterdir()), ["worker.lock"])

    def test_a_copy_whose_deletion_is_cut_short_is_never_found_under_its_name(self):
        # rmtree took the reads and the process died before the folder went: the next analysis of the
        # same reads found "its" copy, without the file, and was refused; the sweep left it for a day besides
        real = shutil.rmtree

        def cut(path, *arguments, **options):
            if Path(path).parent.name == "imports":
                (Path(path) / "input.gz").unlink()
                raise KeyboardInterrupt
            return real(path, *arguments, **options)
        with patch("metapool.runtime.wsl_worker.shutil.rmtree", cut), self.assertRaises(KeyboardInterrupt):
            self.release()
        self.assertFalse(self.imported.exists())
        self.assertEqual([path.name[:11] for path in self.imported.parent.iterdir()], [".importing-"])
        self.assertTrue(self.release()["released"])

    def test_a_link_in_place_of_the_copies_is_not_followed(self):
        # the sweep refused such a link and a release followed it, into a folder that is not MetaPool's
        imports = self.imported.parent
        elsewhere = imports.with_name("somewhere else")
        imports.rename(elsewhere)
        try:
            imports.symlink_to(elsewhere, target_is_directory=True)
        except OSError:
            self.skipTest("this account may not make links")
        self.assertTrue(self.release()["released"])
        self.assertTrue((elsewhere / self.imported.name / "input.gz").is_file())

    def test_a_create_asked_again_answers_the_job_it_made(self):
        key = "c" * 32
        run, _ = self.store.paths(RUN)
        manifest = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
        manifest["request_key"], manifest["input_provenance"] = key, {"input1": {"sha256": "0" * 64}}
        atomic_json(run / "manifest.json", manifest)
        atomic_json(run / "manifest.sha256.json", {"sha256": sha256_file(run / "manifest.json")})
        self.service.controller.load = self.store.load
        with patch.object(WorkerService, "_spec", side_effect=AssertionError("nothing is imported again")):
            answer = self.service.dispatch("create", {"spec": {}, "request_key": key})
        self.assertEqual(answer["run_id"], RUN)
        self.assertEqual(answer["input_receipts"], {"input1": {"sha256": "0" * 64}})
        for bad in ("C" * 32, "c" * 31, 7):
            with self.subTest(key=bad), self.assertRaisesRegex(WorkerError, "request key"):
                self.service.dispatch("create", {"spec": {}, "request_key": bad})
        with self.assertRaisesRegex(WorkerError, "request key"):
            self.service.dispatch("preflight", {"spec": {}, "request_key": key})

    def test_the_output_drive_is_a_drive_letter_and_only_for_a_create(self):
        # refused before any input is read; written in the job's manifest (jobs.create)
        with patch.object(WorkerService, "_spec", side_effect=AssertionError("refused before the inputs")):
            for bad in ("g:", "G:\\", "GG:", "", 7):
                with self.subTest(drive=bad), self.assertRaisesRegex(WorkerError, "Output drive must be a drive letter"):
                    self.service.dispatch("create", {"spec": {}, "request_key": "c" * 32, "output_drive": bad})
            with self.assertRaisesRegex(WorkerError, "Output drive must be a drive letter"):
                self.service.dispatch("preflight", {"spec": {}, "output_drive": "G:"})

    def test_comparisons_stay_with_the_job(self):
        # a comparison with another Kaiju output is in no copy the window keeps
        run, _ = self.store.paths(RUN)
        report = run / "comparisons" / ("9" * 64) / "comparison.json"
        report.parent.mkdir(parents=True)
        report.write_text("{}", encoding="utf-8")
        self.release()
        self.assertTrue(report.is_file())

    def test_an_import_taken_since_the_job_was_made_is_kept(self):
        # a create in another process may have taken this copy after this job was made and
        # not published its own job yet; taking a copy touches it (_import_input)
        import os
        run, _ = self.store.paths(RUN)
        later = (run / "manifest.json").stat().st_mtime + 60
        os.utime(self.imported, (later, later))
        self.release()
        self.assertTrue((self.imported / "input.gz").is_file())

    def test_a_release_cut_short_is_shown_released_and_a_lost_flag_is_written_again(self):
        # the release record decides — files may be gone before the flag is written
        run, _ = self.store.paths(RUN)
        self.service.controller.load = self.store.load
        self.assertNotIn("released", self.service.state(RUN))
        atomic_json(run / "release.json", {"state": "releasing"})
        self.assertTrue(self.service.state(RUN)["released"])
        self.service.controller.list_runs = self.store.list_runs
        self.assertTrue(self.service.history({})["runs"][0]["released"])
        (run / "release.json").unlink()
        self.release()
        # stopped after the record said released and before the state did: asked again, written
        state = self.store.load(RUN)
        atomic_json(run / "state.json", {key: value for key, value in state.items()
                                         if key not in {"released", "manifest", "spec", "can_resume"}})
        self.assertNotIn("released", self.store.load(RUN))
        self.release()
        self.assertTrue(self.store.load(RUN)["released"])

    def test_a_create_cut_short_is_not_the_job_of_its_key(self):
        # its manifest written, its manifest hash and state not: it never ran, cannot load
        key = "c" * 32
        self.service.controller.load = self.store.load
        broken = "20261208-110000-0123456789ab"
        run, _ = self.store.paths(broken)
        run.mkdir(parents=True)
        atomic_json(run / "manifest.json", {"schema_version": 1, "run_id": broken, "request_key": key})
        self.assertEqual(self.service.dispatch("find_created", {"request_key": key}), {"run_id": None})
        good, _ = self.store.paths(RUN)
        manifest = json.loads((good / "manifest.json").read_text(encoding="utf-8"))
        atomic_json(good / "manifest.json", dict(manifest, request_key=key))
        atomic_json(good / "manifest.sha256.json", {"sha256": sha256_file(good / "manifest.json")})
        found = self.service.dispatch("find_created", {"request_key": key})
        self.assertEqual((found["run_id"], found["state"]["state"]), (RUN, "completed"))
        with self.assertRaisesRegex(WorkerError, "request key"):
            self.service.dispatch("find_created", {"request_key": "C" * 32})

    def test_the_drive_of_the_linux_disk_is_asked_as_it_is_now(self):
        from metapool.platform.disk import Room
        with patch("metapool.platform.disk.room", return_value=Room(1, 1, 1, "G:")):
            self.assertEqual(self.service.dispatch("linux_drive", {}), {"drive": "G:"})
        with patch("metapool.platform.disk.room", return_value=Room(1, 1)):
            self.assertEqual(self.service.dispatch("linux_drive", {}), {"drive": None})


class CompletedResultTests(unittest.TestCase):
    def test_a_released_job_is_delivered_without_its_deleted_files(self):
        # jobs._completed_result: completed stays completed; the window opens its copy
        from metapool.runtime.jobs import JobController
        with tempfile.TemporaryDirectory() as folder:
            controller = JobController(folder)
            run, _ = controller.store.paths(RUN)
            (run / "results").mkdir(parents=True)
            atomic_json(run / "manifest.json", {"schema_version": 1, "run_id": RUN, "spec": {"mode": "greedy_replay"}})
            atomic_json(run / "manifest.sha256.json", {"sha256": sha256_file(run / "manifest.json")})
            atomic_json(run / "state.json", {"run_id": RUN, "state": "completed"})
            atomic_json(run / "results" / "completion.json", {"schema_version": 1, "files": {
                "classification.tsv": {"path": str(run / "results" / "classification.tsv"), "sha256": "0" * 64,
                                       "size_bytes": 1}}})
            with self.assertRaises(Exception):
                controller._completed_result(RUN)            # not released: its files are verified
            atomic_json(run / "release.json", {"state": "released"})
            self.assertEqual(controller._completed_result(RUN), run / "results" / "classification.tsv")


if __name__ == "__main__":
    unittest.main()
