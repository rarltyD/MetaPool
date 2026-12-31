"""Lifecycle checks use a fake biological engine and real cancellable processes."""

from dataclasses import replace
from contextlib import contextmanager
import errno
import gc
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)
from metapool.core.models import KaijuProfile
from metapool.engines.kaiju.output import parse_results
from metapool.engines.kaiju.registry import EngineError, sha256_file
from metapool.platform.process import MemoryBudgetExceeded, ProcessCancelled, ProcessRunner
from metapool.results.greedy_replay import all_parts_memory_mb, part_memory_mb, session_memory_mb
from metapool.platform.disk import FLOOR, GIB, Room
from metapool import kaiju_pins
from metapool.database.format import INDEX_FORMAT
from metapool.runtime.jobs import READ_ONLY_MESSAGE, JobController, JobError, JobSpec
from metapool.runtime.store import atomic_json


class JobTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.engine = self.root / "engines" / "kaiju" / "test"
        self.engine.mkdir(parents=True)
        (self.engine / "kaiju.exe").write_bytes(b"fake engine identity")
        # not "1.10.3": the catalogue refuses a Kaiju 1.10.3 database whose index format it cannot read for the
        # end-of-BWT window, and this fixture's index is fake ("test-fmi")
        self.engine_data = {"schema_version": 1, "engine_name": "kaiju", "build_id": "test",
                            "upstream_version": "0-fixture",
                            "upstream_commit": "a36cd21d1c04d17a4f7e3744c17e8e8508e69e3b",
                            "build_kind": "upstream", "patchset": None,
                            "platform": "windows-native" if os.name == "nt" else "linux",
                            "adapter_protocol": "kaiju-dna-v1", "index_format": "test-fmi",
                            "executables": {"kaiju": {"path": "kaiju.exe",
                                                        "sha256": sha256_file(self.engine / "kaiju.exe")}}}
        atomic_json(self.engine / "engine.json", self.engine_data)
        self.database = self.root / "database"
        self.database.mkdir()
        (self.database / "nodes.dmp").write_text("1\t|\t1\t|\tno rank\t|\n"
                                                 "100\t|\t1\t|\tsuperkingdom\t|\n"
                                                 "110\t|\t100\t|\tspecies\t|\n"
                                                 "120\t|\t100\t|\tspecies\t|\n", encoding="utf-8")
        self.reads = self.root / "reads.fna"
        self.reads.write_text(">repeated original\nATGCGTAAC\n>repeated original\nAGTCTATAT\n", encoding="utf-8")
        self.behavior = {"calls": [], "fail": None, "block": None, "malformed": None}
        self.ready = threading.Event()
        behavior, ready = self.behavior, self.ready

        class FakeAdapter:
            def __init__(self, engine, runner):
                self.runner = runner

            def inspect_engine(self, **kwargs):
                return {"cli_checked": True}

            def run_partition(self, **params):
                part = Path(params["index"]).stem
                behavior["calls"].append((part, params))
                output = Path(params["output"])
                if behavior["fail"] == part:
                    output.write_text("U\tmp000000000001\t0\n", encoding="utf-8")
                    raise subprocess.CalledProcessError(3, ["fake-kaiju"])
                if behavior["block"] == part:
                    # A real OS child must terminate promptly and leave no
                    # certified checkpoint despite producing a partial file.
                    ready.set()
                    self.runner.run([sys.executable, "-c",
                                     "from pathlib import Path; import sys,time; "
                                     "Path(sys.argv[1]).write_text('U\\tmp000000000001\\t0\\n'); "
                                     "time.sleep(1200)", str(output)],
                                    cwd=output.parent,
                                    stdout=str(params["log_prefix"]) + ".stdout.log",
                                    stderr=str(params["log_prefix"]) + ".stderr.log")
                    return
                if behavior["malformed"] == "missing":
                    text = "U\tmp000000000001\t0\n"
                elif behavior["malformed"] == "duplicate":
                    text = "U\tmp000000000001\t0\nU\tmp000000000001\t0\n"
                elif part == "part2":
                    text = "C\tmp000000000002\t120\t22\nC\tmp000000000001\t120\t22\n"
                else:
                    text = "U\tmp000000000002\t0\nC\tmp000000000001\t110\t11\n"
                output.write_text(text, encoding="utf-8")

        self.adapter_factory = FakeAdapter
        self.controller = JobController(self.root, adapter_factory=FakeAdapter)
        self.make_database(1)

    def make_database(self, parts):
        values = []
        for number in range(1, parts + 1):
            path = self.database / f"part{number}.fmi"
            path.write_bytes(f"index {number}".encode())
            values.append({"id": f"part{number}", "index": path.name,
                           "sha256": sha256_file(path), "protein_residues": 100})
        data = {"schema_version": 1, "db_id": "fake", "index_format": "test-fmi",
                "ready": True, "taxonomy": {"path": "nodes.dmp",
                                             "sha256": sha256_file(self.database / "nodes.dmp")},
                "parts": values, "protein_residues": parts * 100}
        atomic_json(self.database / "database.json", data)

    def spec(self, **kwargs):
        return JobSpec("test", self.database, self.reads, **kwargs)

    def tearDown(self):
        self.temporary.cleanup()

    def test_monolithic_complete_normalizes_order_and_keeps_duplicate_headers(self):
        events = []
        self.controller.on_progress = events.append
        run_id = self.controller.create(self.spec())
        result = self.controller.execute(run_id)
        self.assertEqual([r.object_id for r in parse_results(result)],
                         ["mp000000000001", "mp000000000002"])
        state = self.controller.load(run_id)
        self.assertEqual((state["state"], state["objects"], state["classified"]),
                         ("completed", 2, 1))
        self.assertFalse(state["can_resume"])
        mapping = [json.loads(line) for line in (result.parent / "reads.jsonl").read_text().splitlines()]
        self.assertEqual([row["header1"] for row in mapping], ["repeated original"] * 2)
        self.assertEqual(events[-1].result_path, result)
        self.assertTrue(Path(state["objects_tsv"]).is_file())
        self.assertFalse(json.loads((result.parent / "summary.json").read_text())["low_ram_certified"])
        calls = len(self.behavior["calls"])
        self.assertEqual(self.controller.execute(run_id), result)
        self.assertEqual(len(self.behavior["calls"]), calls)

    def test_a_completed_job_is_delivered_without_rerunning_or_losing_its_state(self):
        # run again by Show or an export, a finished job would become a failed or cancelled one
        # with a full disk, a moved database or a cancel.
        from collections import namedtuple
        import shutil as shell
        import threading
        from metapool.runtime import jobs as jobs_module
        run_id = self.controller.create(self.spec())
        result = self.controller.execute(run_id)
        calls = len(self.behavior["calls"])
        usage = namedtuple("usage", "total used free")
        with patch.object(jobs_module.shutil, "disk_usage", lambda path: usage(10 ** 9, 10 ** 9 - 1000, 1000)):
            self.assertEqual(self.controller.execute(run_id), result)
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(ProcessCancelled):
            self.controller.execute(run_id, cancel_event=cancel)
        self.assertEqual(self.controller.load(run_id)["state"], "completed")
        moved = Path(str(self.database) + "-moved")
        shell.move(str(self.database), str(moved))
        try:
            self.assertEqual(self.controller.execute(run_id), result)
        finally:
            shell.move(str(moved), str(self.database))
        state = self.controller.load(run_id)
        self.assertEqual((state["state"], state["result_path"]), ("completed", str(result)))
        self.assertEqual(len(self.behavior["calls"]), calls)
        # A damaged result is refused, and the job still is not marked failed.
        (result.parent / "summary.json").write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(JobError, "changed or is missing"):
            self.controller.execute(run_id)
        self.assertEqual(self.controller.load(run_id)["state"], "completed")

    def batch_spec(self):
        first, second = self.root / "sample A.fna", self.root / "sample B.fna"
        first.write_text(">a1 original\nATGCGTAAC\n", encoding="utf-8")
        second.write_text(">b1 original\nAGTCTATAT\n", encoding="utf-8")
        return JobSpec("test", self.database, first, extra_samples=((second, None),),
                       sample_labels=("Образец A", "Образец B")), first, second

    def test_the_taxonomy_of_a_finished_analysis_is_found_without_its_reads(self):
        """The copies of the reads are deleted once an analysis is a day old; a comparison needs only the database."""
        names = self.database / "names.dmp"
        names.write_text("1\t|\troot\t|\t\t|\tscientific name\t|\n", encoding="utf-8")
        description = json.loads((self.database / "database.json").read_text(encoding="utf-8"))
        atomic_json(self.database / "database.json", dict(description, names={"path": "names.dmp", "sha256": sha256_file(names)}))
        run_id = self.controller.create(self.spec())
        self.controller.execute(run_id)
        self.reads.unlink()
        manifest = self.controller.store.manifest(run_id)
        with self.assertRaises((FileNotFoundError, JobError)):
            self.controller._restore(run_id)
        database = self.controller.finished_database(manifest)
        self.assertEqual((database.names, database.manifest_sha256), (names.resolve(), manifest["database"]["manifest_sha256"]))
        text = names.read_text(encoding="utf-8")
        names.write_text(text.replace("root", "Root"), encoding="utf-8")
        with self.assertRaisesRegex(EngineError, "taxonomy names changed"):
            self.controller.finished_database(manifest)
        names.write_text(text, encoding="utf-8")
        atomic_json(self.database / "database.json", dict(description, names={"path": "names.dmp", "sha256": sha256_file(names)}, note="new"))
        with self.assertRaisesRegex(JobError, "database changed since"):
            self.controller.finished_database(manifest)

    def test_batch_searches_once_and_splits_into_independent_samples(self):
        spec, first, second = self.batch_spec()
        run_id = self.controller.create(spec)
        manifest = self.controller.store.manifest(run_id)
        self.assertEqual(manifest["spec"]["sample_labels"], ["Образец A", "Образец B"])
        self.assertIn("sample2_input1", manifest["inputs"])
        result = self.controller.execute(run_id)
        # One engine call for the one part covers both samples.
        self.assertEqual(len(self.behavior["calls"]), 1)
        results = result.parent
        summaries = [json.loads((results / f"samples/{n}/report/summary.json").read_text(encoding="utf-8"))
                     for n in ("01", "02")]
        self.assertEqual([(s["objects"], s["classified"]) for s in summaries], [(1, 1), (1, 0)])
        mapping = [json.loads(line) for line in (results / "samples/02/reads.jsonl").read_text().splitlines()]
        self.assertEqual((mapping[0]["ordinal"], mapping[0]["batch_ordinal"], mapping[0]["id"]),
                         (1, 2, "mp000000000002"))
        compare = (results / "batch/compare_final.tsv").read_text(encoding="utf-8").splitlines()
        self.assertEqual(compare[0].split("\t")[3:5], ["Образец A", "Образец B"])
        self.assertEqual(compare[1].split("\t")[:1] + compare[1].split("\t")[3:5], ["110", "1", "0"])
        self.assertTrue((results / "batch/compare_species.tsv").is_file())
        certificate = json.loads((results / "completion.json").read_text(encoding="utf-8"))
        self.assertIn("samples/02/report/results.sqlite", certificate["files"])
        self.assertIn("batch/samples.json", certificate["files"])
        self.assertEqual(json.loads((results / "summary.json").read_text())["batch"]["objects"], 2)
        calls = len(self.behavior["calls"])
        self.assertEqual(self.controller.execute(run_id), result)
        self.assertEqual(len(self.behavior["calls"]), calls)

    def test_a_finished_job_without_its_certificate_is_not_searched_again(self):
        run_id = self.controller.create(self.spec())
        result = self.controller.execute(run_id)
        calls = len(self.behavior["calls"])
        (result.parent / "completion.json").unlink()
        with self.assertRaisesRegex(JobError, "certificate is missing"):
            self.controller.execute(run_id)
        self.assertEqual(len(self.behavior["calls"]), calls)         # no engine ran
        self.assertEqual(self.controller.store.load(run_id)["state"], "completed")
        self.assertTrue(result.is_file())                            # and its results are where they were

    def test_batch_pins_every_sample_and_rejects_mixed_pairing(self):
        spec, first, second = self.batch_spec()
        run_id = self.controller.create(spec)
        second.write_text(">b1 original\nAAAAAAAAA\n", encoding="utf-8")
        with self.assertRaisesRegex(JobError, "sample2_input1"):
            self.controller.execute(run_id)
        with self.assertRaisesRegex(ValueError, "single-end, or all paired-end"):
            JobSpec("test", self.database, first, extra_samples=((second, second),))
        with self.assertRaisesRegex(ValueError, "name every sample"):
            JobSpec("test", self.database, first, extra_samples=((second, None),), sample_labels=("one",))

    def test_unreadable_input_names_the_users_file_not_the_imported_copy(self):
        imported = self.root / "input.reads"
        imported.write_bytes(b"@r\xe9\nACGT\n+\nIIII\n")
        run_id = self.controller.create(JobSpec("test", self.database, imported),
                                        input_provenance={"input1": {"origin": r"C:\Users\me\Проба 7.fq"}})
        with self.assertRaisesRegex(JobError, r"File “Проба 7\.fq”: Input Проба 7\.fq is not UTF-8 text at line 1"):
            self.controller.execute(run_id)
        spec, first, second = self.batch_spec()
        second.write_bytes(b"\x1f\x8b broken gzip")
        run_id = self.controller.create(spec)
        with self.assertRaisesRegex(JobError, "File “Образец B”: .*damaged or truncated gzip"):
            self.controller.execute(run_id)

    def test_a_turn_keeps_its_request_key_and_output_drive_in_its_manifest(self):
        # the drive a turn's results are saved to, for the room of a levels job
        run_id = self.controller.create(self.spec(), request_key="c" * 32, output_drive="G:")
        manifest = self.controller.store.manifest(run_id)
        self.assertEqual((manifest["request_key"], manifest["output_drive"]), ("c" * 32, "G:"))
        for bad in ("g:", "G:\\", "GG:", ""):
            with self.subTest(drive=bad), self.assertRaisesRegex(JobError, "Output drive must be a drive letter"):
                self.controller.create(self.spec(), output_drive=bad)
        plain = self.controller.store.manifest(self.controller.create(self.spec()))
        self.assertNotIn("output_drive", plain)
        self.assertNotIn("request_key", plain)

    def test_empty_sample_in_batch_is_named(self):
        spec, first, second = self.batch_spec()
        second.write_text("", encoding="utf-8")
        run_id = self.controller.create(spec)
        with self.assertRaisesRegex(JobError, "Образец B"):
            self.controller.execute(run_id)

    def test_kaiju_outputs_join_the_completion_certificate_only_with_names(self):
        calls = []

        def fake_outputs(destination, **kwargs):
            calls.append(kwargs)
            destination.mkdir()
            (destination / "krona.html").write_text("chart", encoding="utf-8")
            return {}

        self.controller.postprocess = object()
        with patch("metapool.results.kaiju_outputs.build_kaiju_outputs", side_effect=fake_outputs):
            run_id = self.controller.create(self.spec())
            result = self.controller.execute(run_id)
        # The fake database has no names.dmp: Kaiju helpers need it, so skip.
        self.assertEqual(calls, [])
        self.assertFalse((result.parent / "kaiju").exists())
        (self.database / "names.dmp").write_text("110\t|\tSpecies\t|\t\t|\tscientific name\t|\n", encoding="utf-8")
        data = json.loads((self.database / "database.json").read_text(encoding="utf-8"))
        data["names"] = {"path": "names.dmp", "sha256": sha256_file(self.database / "names.dmp")}
        atomic_json(self.database / "database.json", data)
        with patch("metapool.results.kaiju_outputs.build_kaiju_outputs", side_effect=fake_outputs):
            run_id = self.controller.create(self.spec())
            result = self.controller.execute(run_id)
        self.assertEqual(len(calls), 1)
        self.assertEqual(Path(calls[0]["report"]).name, "report")
        certificate = json.loads((result.parent / "completion.json").read_text(encoding="utf-8"))
        self.assertIn("kaiju/krona.html", certificate["files"])

    def test_a_stopped_mem_job_keeps_the_count_of_the_parts_it_folded(self):
        """MEM says how many parts it has folded as it goes. A stop must not report fewer: the window would
        say «0 of 3» while two parts are in the workspace, and the user would think the resume starts anew."""
        from metapool.core.models import RunState

        pin = self.controller._pin   # the fixture's index is fake, so the MEM gate of _pin is stepped over

        def fold_then_stop(controller, run_id, *args, **kwargs):
            controller._emit(run_id, RunState.RUNNING, 1, "MEM v2: parts folded 1 of 1")
            raise JobError("simulated stop")

        self.controller.mem_v2 = SimpleNamespace(verify=lambda: None, root=self.root)
        with patch.object(type(self.controller), "_pin",
                          lambda _self, spec, **kwargs: pin(replace(spec, mode="monolithic"), **kwargs)), \
                patch.object(self.controller, "_check_native_residues", lambda *args: None), \
                patch("metapool.runtime.mem_v2_jobs.run_mem_v2", side_effect=fold_then_stop):
            run_id = self.controller.create(replace(self.spec(), mode="mem_replay", profile=KaijuProfile()))
            with self.assertRaisesRegex(JobError, "simulated stop"):
                self.controller.execute(run_id)
        record = [row for row in self.controller.store.list_runs() if row["run_id"] == run_id][0]
        self.assertEqual(record["state"], "failed")
        self.assertEqual(record["completed_parts"], 1)

    def test_names_changed_while_the_tables_are_made_do_not_reach_the_result(self):
        """The names and the tree the report takes are the pinned ones. They are read after the last look at the
        database, and the report holds them against themselves only, so they are held against their pins once more
        before the result is published (the parts, hundreds of GB, are not read again)."""
        names = self.database / "names.dmp"
        names.write_text("110\t|\tSpecies\t|\t\t|\tscientific name\t|\n", encoding="utf-8")
        data = json.loads((self.database / "database.json").read_text(encoding="utf-8"))
        data["names"] = {"path": "names.dmp", "sha256": sha256_file(names)}
        atomic_json(self.database / "database.json", data)

        def change_the_names(spec, **kwargs):
            names.write_text("110\t|\tAnother species\t|\t\t|\tscientific name\t|\n", encoding="utf-8")
            return None

        run_id = self.controller.create(self.spec())
        with patch("metapool.runtime.final_tables.write_tables", side_effect=change_the_names):
            with self.assertRaisesRegex(EngineError, "taxonomy names changed"):
                self.controller.execute(run_id)
        self.assertFalse((self.root / "runs" / run_id / "results").exists())

    def test_legacy_monolithic_snapshot_without_new_replay_pins_can_resume(self):
        # Old mono snapshots did not contain replay_sources. Their ordinary
        # classification uses the pinned FMI, not the newly available replay.
        data = json.loads((self.database / "database.json").read_text(encoding="utf-8"))
        source = self.database / "part1.faa"
        ledger = self.database / "records.jsonl"
        source.write_text(">one_110\nACDEFGHIKLM\n", encoding="ascii")
        ledger.write_text('{"ordinal":1}\n', encoding="ascii")
        data["parts"][0].update(prepared=source.name, prepared_sha256=sha256_file(source))
        data["record_ledger"] = {"path": ledger.name, "sha256": sha256_file(ledger)}
        atomic_json(self.database / "database.json", data)
        current_id = self.controller.create(self.spec())
        legacy = self.controller.store.manifest(current_id)
        del legacy["database"]["replay_sources"]
        legacy_id = self.controller.store.create(legacy)
        result = self.controller.execute(legacy_id)
        self.assertEqual(len(list(parse_results(result))), 2)
        self.assertEqual(self.controller.load(legacy_id)["state"], "completed")

    def test_resume_after_a_failed_part_runs_it_again(self):
        run_id = self.controller.create(self.spec())
        self.behavior["fail"] = "part1"
        with self.assertRaises(subprocess.CalledProcessError):
            self.controller.execute(run_id)
        self.assertEqual(self.controller.load(run_id)["completed_parts"], 0)
        self.assertFalse((self.root / "runs" / run_id / "results").exists())
        self.behavior["fail"] = None
        result = self.controller.execute(run_id)
        self.assertEqual([part for part, _ in self.behavior["calls"]], ["part1", "part1"])
        self.assertEqual(len(list(parse_results(result))), 2)

    def test_a_read_only_workspace_refuses_the_job_and_names_the_cause(self):
        # Linux remounts a damaged ext4 volume read-only, and a job there would end with a
        # bare OSError Errno 30 from the first write it tries. The workspace check refuses
        # before the work starts.
        with patch("metapool.runtime.jobs.os.access", return_value=False):
            with self.assertRaises(JobError) as refused:
                JobController._disk_check(self.root)
        self.assertEqual(str(refused.exception), READ_ONLY_MESSAGE)
        self.assertIn("read-only", str(refused.exception))
        # the free-space refusal is untouched (below the guard's floor)
        with patch("metapool.runtime.jobs.shutil.disk_usage",
                   return_value=SimpleNamespace(total=0, used=0, free=0)):
            with self.assertRaisesRegex(JobError, "nearly full") as full:
                JobController._disk_check(self.root)
        # marked, so that a Greedy-by-levels group it stopped is planned smaller
        self.assertEqual(full.exception.low_space.free, 0)
        JobController._disk_check(self.root)   # a writable workspace still passes
        # a workspace that the run has not created yet must not read as read-only
        JobController._disk_check(self.root / "work" / "not-created-yet" / "parts")

    def test_a_write_failing_mid_job_is_reported_as_the_read_only_cause(self):
        # On a read-only file system the record of the failure cannot be written
        # either, so the raised error is all the window gets to show.
        run_id = self.controller.create(self.spec())

        def read_only(path):
            raise OSError(errno.EROFS, "Read-only file system", str(path))

        with patch.object(JobController, "_disk_check", staticmethod(read_only)):
            with self.assertRaises(JobError) as stopped:
                self.controller.execute(run_id)
        self.assertEqual(str(stopped.exception), READ_ONLY_MESSAGE)
        self.assertIsInstance(stopped.exception.__cause__, OSError)
        self.assertEqual(stopped.exception.__cause__.errno, errno.EROFS)
        self.assertFalse((self.root / "runs" / run_id / "results").exists())

    def test_the_disk_guard_stops_a_job_with_the_cause_and_it_resumes_with_room(self):
        # inside WSL Linux reported the room of its 1 TB virtual disk while the
        # SSD under it had run out. The guard stops a job below the floor,
        # as the Stop button does, and the window is told why; the job stays resumable.
        from metapool.runtime import jobs as jobs_module
        run_id = self.controller.create(self.spec())
        low = Room(3 * GIB, 900 * GIB, 3 * GIB, "G:")

        class FiringGuard:
            def __init__(self, paths, stop, **options):
                self.stop, self.low = stop, None

            def start(self):
                self.low = low
                self.stop()
                return self

            def close(self):
                pass

        events = []
        self.controller.on_progress = events.append
        with patch.object(jobs_module, "DiskGuard", FiringGuard):
            with self.assertRaises(JobError) as stopped:
                self.controller.execute(run_id)
        message = str(stopped.exception)
        # its traceback still holds the half-read input open, which Windows will not delete
        del stopped
        gc.collect()
        self.assertIn("The disk is nearly full: only 3.0 GiB can still be written on drive G:", message)
        self.assertIn(f"stops below {FLOOR / GIB:.1f} GiB", message)
        state = self.controller.load(run_id)
        self.assertEqual(state["state"], "failed")
        self.assertIn("nearly full", state["error"])
        self.assertTrue(any("Analysis stopped: The disk is nearly full" in (event.message or "") for event in events))
        # with room again the same job finishes, as from a Stop
        result = self.controller.execute(run_id)
        self.assertEqual(self.controller.load(run_id)["state"], "completed")
        self.assertEqual(len(list(parse_results(result))), 2)

    def test_a_stopped_job_does_not_ask_for_the_room_of_its_reads_again(self):
        """Its reads are copied and canonical: a job stopped when its files were the largest could not go on, although it had what it needed."""
        from metapool.runtime import jobs as jobs_module
        self.behavior["fail"] = "part1"
        run_id = self.controller.create(self.spec())
        with self.assertRaises(subprocess.CalledProcessError):
            self.controller.execute(run_id)
        self.behavior["fail"] = None
        waiting = self.controller.create(self.spec())       # not begun: its reads are still to be written
        little = Room(FLOOR + GIB, 900 * GIB, FLOOR + GIB, "G:")
        with patch.object(jobs_module, "START_FACTOR", 10 ** 9), patch.object(jobs_module, "room", return_value=little):
            with self.assertRaisesRegex(JobError, "Starting this analysis needs"):
                self.controller.create(self.spec())
            with self.assertRaisesRegex(JobError, "Starting this analysis needs"):
                self.controller.execute(waiting)
            self.assertTrue(self.controller.execute(run_id).is_file())
        self.assertEqual(self.controller.load(run_id)["state"], "completed")
        self.assertTrue(self.controller.execute(waiting).is_file())

    def test_a_disk_that_fills_mid_job_is_named_as_the_cause(self):
        # if the disk fills before the guard sees it, the bare ENOSPC is not what
        # the window shows.
        run_id = self.controller.create(self.spec())

        def full(path):
            raise OSError(errno.ENOSPC, "No space left on device", str(path))

        with patch.object(JobController, "_disk_check", staticmethod(full)):
            with self.assertRaises(JobError) as stopped:
                self.controller.execute(run_id)
        self.assertIn("The disk is nearly full", str(stopped.exception))
        self.assertEqual(stopped.exception.__cause__.errno, errno.ENOSPC)

    def test_a_job_is_not_started_below_the_floor(self):
        # the floor counts on top of the startup reserve
        from metapool.runtime import jobs as jobs_module
        with patch.object(jobs_module, "room", return_value=Room(FLOOR, FLOOR)):
            with self.assertRaisesRegex(JobError, "Starting this analysis needs"):
                self.controller.create(self.spec())
        with patch.object(jobs_module, "room", return_value=Room(FLOOR + 1 * GIB, FLOOR + 1 * GIB)):
            self.controller.create(self.spec())

    def test_the_disk_messages_reach_the_window_in_russian(self):
        from metapool.gui import i18n
        from metapool.platform.disk import low_space_message
        message = "Analysis stopped: " + low_space_message(Room(3 * GIB, 900 * GIB, 3 * GIB, "G:"))
        russian = i18n.translate_runtime(message, "ru")
        self.assertIn("Диск почти заполнен: записать можно ещё только 3.0 GiB на диске G:", russian)
        self.assertIn("сжатия", russian)
        self.assertNotIn("nearly full", russian)
        plain = i18n.translate_runtime(low_space_message(Room(3 * GIB, 3 * GIB)), "ru")
        self.assertIn("только 3.0 GiB. MetaPool", plain)

    def test_the_read_only_message_reaches_the_window_in_russian(self):
        from metapool.gui import i18n
        self.assertIn(READ_ONLY_MESSAGE, i18n.RUNTIME)
        russian = i18n.translate_runtime("Analysis stopped: " + READ_ONLY_MESSAGE, "ru")
        self.assertTrue(russian.startswith("Анализ остановлен: "), russian[:40])
        self.assertNotIn("read-only", russian)

    def start_blocked(self):
        run_id = self.controller.create(self.spec())
        self.behavior["block"] = "part1"
        errors = []

        def execute():
            try:
                self.controller.execute(run_id)
            except Exception as error:
                errors.append(error)

        thread = threading.Thread(target=execute)
        thread.start()
        self.assertTrue(self.ready.wait(60))
        partial = self.root / "work" / run_id / "parts" / "000001.partial.tsv"
        deadline = time.monotonic() + 60
        while not partial.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(partial.exists())
        return run_id, thread, errors

    def test_cancel_real_child_retains_only_complete_parts_and_resumes(self):
        run_id, thread, errors = self.start_blocked()
        self.controller.cancel()
        thread.join(60)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(errors[0], ProcessCancelled)
        state = self.controller.load(run_id)
        self.assertEqual((state["state"], state["completed_parts"]), ("cancelled", 0))
        self.assertTrue(state["can_resume"])
        self.assertFalse((self.root / "work" / run_id / "parts" / "000001.checkpoint.json").exists())
        self.behavior["block"] = None
        self.controller.execute(run_id)
        self.assertEqual([p for p, _ in self.behavior["calls"]], ["part1", "part1"])

    def test_second_worker_cannot_clobber_active_job_state(self):
        run_id, thread, errors = self.start_blocked()
        second = JobController(self.root, adapter_factory=self.adapter_factory)
        with self.assertRaisesRegex(JobError, "running worker"):
            second.execute(run_id)
        self.assertEqual(self.controller.load(run_id)["state"], "running")
        self.assertFalse(self.controller.load(run_id)["can_resume"])
        self.controller.cancel()
        thread.join(60)
        self.assertIsInstance(errors[0], ProcessCancelled)

    def test_a_failure_is_written_down_while_the_job_is_held(self):
        # the job was let go first and taken again to write the failure: another window could go on
        # with it in between, and its finished analysis was then shown as failed
        from metapool.runtime.store import file_lock_busy
        run_id = self.controller.create(self.spec())
        lock = self.controller.store.paths(run_id)[1] / "worker.lock"
        told = []
        self.controller.on_progress = lambda event: told.append((event.state.value, file_lock_busy(lock)))
        self.behavior["fail"] = "part1"
        with self.assertRaises(subprocess.CalledProcessError):
            self.controller.execute(run_id)
        self.assertEqual(told[-1], ("failed", True))
        self.assertEqual(self.controller.load(run_id)["state"], "failed")
        self.assertFalse(file_lock_busy(lock))
        # and what goes wrong once the results are there does not make them failed
        self.behavior["fail"] = None
        acquire = self.controller.store.acquire

        @contextmanager
        def acquired(asked):
            with acquire(asked):
                yield
            raise OSError(errno.EIO, "the lock's folder cannot be removed")
        with patch.object(self.controller.store, "acquire", acquired), self.assertRaises(OSError):
            self.controller.execute(run_id)
        self.assertEqual(self.controller.load(run_id)["state"], "completed")

    def test_engines_left_running_are_stopped_before_anything_is_checked(self):
        # they were stopped after the checks of memory and disk, which refuse while they hold both
        run_id = self.controller.create(self.spec())
        steps = []
        with patch("metapool.runtime.jobs.stop_left_behind", lambda *folders: steps.append(folders) or []), \
                patch.object(JobController, "_restore", side_effect=JobError("not enough memory")), \
                self.assertRaisesRegex(JobError, "not enough memory"):
            self.controller.execute(run_id)
        self.assertEqual(steps, [self.controller.store.paths(run_id)])

    def test_a_list_of_the_jobs_does_not_refuse_a_start(self):
        # whether a job runs is seen by taking its lock for an instant; a start at that instant was refused
        import threading
        from metapool.runtime.store import exclusive_file
        run_id = self.controller.create(self.spec())
        lock = self.controller.store.paths(run_id)[1] / "worker.lock"
        held, let_go = threading.Event(), threading.Event()

        def look():
            with exclusive_file(lock):
                held.set()
                let_go.wait(60)
        reader = threading.Thread(target=look)
        reader.start()
        held.wait(60)
        threading.Timer(0.3, let_go.set).start()
        with self.controller.store.acquire(run_id):
            pass
        reader.join()

    def test_modified_input_rejected_before_engine_exec(self):
        run_id = self.controller.create(self.spec())
        self.reads.write_text(">new\nCCC\n", encoding="utf-8")
        with self.assertRaisesRegex(JobError, "input1 changed"):
            self.controller.execute(run_id)
        self.assertFalse(self.behavior["calls"])

    def test_replacing_same_build_with_valid_new_manifest_still_cannot_resume(self):
        run_id = self.controller.create(self.spec())
        (self.engine / "kaiju.exe").write_bytes(b"new valid package")
        self.engine_data["executables"]["kaiju"]["sha256"] = sha256_file(self.engine / "kaiju.exe")
        atomic_json(self.engine / "engine.json", self.engine_data)
        with self.assertRaisesRegex(JobError, "engine build changed"):
            self.controller.execute(run_id)
        self.assertFalse(self.behavior["calls"])

    def test_mutated_database_configuration_rejected(self):
        run_id = self.controller.create(self.spec())
        data = json.loads((self.database / "database.json").read_text())
        data["db_id"] = "changed"
        atomic_json(self.database / "database.json", data)
        with self.assertRaisesRegex(JobError, "database package changed"):
            self.controller.execute(run_id)

    def test_mutated_run_parameters_rejected(self):
        run_id = self.controller.create(self.spec())
        path = self.root / "runs" / run_id / "manifest.json"
        data = json.loads(path.read_text())
        data["spec"]["profile"]["min_length"] = 2
        atomic_json(path, data)
        with self.assertRaisesRegex(JobError, "configuration changed"):
            self.controller.execute(run_id)
        self.assertFalse(self.behavior["calls"])

    def test_partial_and_duplicate_outputs_never_become_checkpoints(self):
        for malformed in ("missing", "duplicate"):
            with self.subTest(malformed=malformed):
                run_id = self.controller.create(self.spec())
                self.behavior["malformed"] = malformed
                with self.assertRaises(JobError):
                    self.controller.execute(run_id)
                self.assertFalse((self.root / "work" / run_id / "parts" / "000001.checkpoint.json").exists())
                self.assertFalse((self.root / "runs" / run_id / "results").exists())

    def test_every_read_is_in_the_answers_once_in_any_order(self):
        # a byte for each read is kept in memory; before, a table of SQLite
        table = self.root / "classification.tsv"

        def look(rows, objects=5):
            table.write_text("".join(f"{row}\n" for row in rows), encoding="utf-8", newline="\n")
            return self.controller._validate_output(table, objects, self.root)
        rows = ["C\tmp000000000003\t110\t65", "U\tmp000000000005\t0", "C\tmp000000000001\t120\t65",
                "U\tmp000000000002\t0", "C\tmp000000000004\t110\t65"]
        self.assertEqual(look(rows), {"objects": 5, "classified": 3})
        self.assertEqual(look([], 0), {"objects": 0, "classified": 0})
        for wrong, said in (
                (rows + [rows[2]], "repeats object mp000000000001"),
                (rows[:4] + [rows[1]], "repeats object mp000000000005"),       # as many rows as there are reads
                (rows[:4], "expected 5 objects, found 4"),
                (rows[:4] + ["U\tmp000000000006\t0"], "unknown object mp000000000006"),
                (rows[:4] + ["U\tmp000000000000\t0"], "unknown object mp000000000000"),
                (rows[:4] + ["U\tmp999999999999\t0"], "unknown object mp999999999999"),
                (rows[:4] + ["U\tmp4\t0"], "unknown object mp4"),
                (rows[:4] + ["U\tmp0000000000004\t0"], "unknown object mp0000000000004"),
                (rows[:4] + ["U\tread 4\t0"], "unknown object read 4")):
            with self.subTest(said=said), self.assertRaisesRegex(JobError, said):
                look(wrong)
        with patch.object(self.controller, "_check_cancelled", side_effect=ProcessCancelled("stop")), \
                self.assertRaises(ProcessCancelled):
            look(rows)

    def test_stale_running_lock_can_recover_after_owner_exit(self):
        run_id = self.controller.create(self.spec())
        lock = self.root / "work" / run_id / "active.lock"
        lock.mkdir()
        atomic_json(lock / "owner.json", {"pid": 2147483647, "token": "dead-owner"})
        self.controller.store.update(run_id, state="running")
        self.assertTrue(self.controller.load(run_id)["can_resume"])
        self.controller.execute(run_id)
        self.assertEqual(self.controller.load(run_id)["state"], "completed")

    def test_process_budget_monitor_aborts_without_completion(self):
        runner = ProcessRunner(memory_limit_mb=1)
        with self.assertRaises(MemoryBudgetExceeded):
            runner.run([sys.executable, "-c", "import time; data=bytearray(16*1024*1024); time.sleep(10)"],
                       cwd=self.root, stdout=self.root / "stdout", stderr=self.root / "stderr")
        self.assertGreater(runner.last_peak_rss_mb, 1)

    def test_interrupted_empty_owner_record_can_recover(self):
        run_id = self.controller.create(self.spec())
        lock = self.root / "work" / run_id / "active.lock"
        lock.mkdir()
        self.controller.store.update(run_id, state="running")
        self.assertTrue(self.controller.load(run_id)["can_resume"])
        self.controller.execute(run_id)
        self.assertEqual(self.controller.load(run_id)["state"], "completed")

    def test_failed_report_never_publishes_and_resume_reuses_complete_parts(self):
        run_id = self.controller.create(self.spec())
        with patch("metapool.runtime.final_tables.build_report", side_effect=OSError("disk report failure")):
            with self.assertRaisesRegex(OSError, "disk report failure"):
                self.controller.execute(run_id)
        self.assertFalse((self.root / "runs" / run_id / "results").exists())
        self.assertEqual(self.controller.load(run_id)["completed_parts"], 1)
        calls = len(self.behavior["calls"])
        result = self.controller.execute(run_id)
        self.assertTrue(result.is_file())
        self.assertEqual(len(self.behavior["calls"]), calls)

    def test_pair_is_one_counted_object_and_original_both_headers_exported(self):
        second = self.root / "reads2.fna"
        second.write_text(">repeated second\nGGGT\n>repeated second\nAGTG\n")
        run_id = self.controller.create(self.spec(input2=second))
        result = self.controller.execute(run_id)
        summary = json.loads((result.parent / "report" / "summary.json").read_text())
        self.assertEqual((summary["objects"], summary["object_type"]), (2, "read_pair"))
        mapping = [json.loads(line) for line in (result.parent / "reads.jsonl").read_text().splitlines()]
        self.assertEqual([row["header2"] for row in mapping], ["repeated second"] * 2)

    def test_pair_checkpoint_cannot_drop_second_input_on_resume(self):
        second = self.root / "reads2.fna"
        second.write_text(">repeated second\nGGGT\n>repeated second\nAGTG\n")
        run_id = self.controller.create(self.spec(input2=second))
        self.behavior["fail"] = "part1"
        with self.assertRaises(subprocess.CalledProcessError):
            self.controller.execute(run_id)
        path = self.root / "work" / run_id / "inputs" / "checkpoint.json"
        data = json.loads(path.read_text())
        del data["files"]["reads2"]
        atomic_json(path, data)
        self.behavior["fail"] = None
        with self.assertRaisesRegex(JobError, "pair mode"):
            self.controller.execute(run_id)



class ReferenceTests(unittest.TestCase):
    """The packed proteins a search merges with and the indexes it searches are of one database."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "nodes.dmp").write_text("1\t|\t1\t|\n2\t|\t1\t|\n", encoding="ascii")
        import struct
        from metapool.database.format import OWN_LETTERS
        for name, (records, residues) in (("1.fmi", (2, 16)), ("2.fmi", (1, 9))):
            (self.root / name).write_bytes(struct.pack("<qii", records + residues, records, 22) + OWN_LETTERS)
        (self.root / "database.json").write_text(json.dumps(
            {"provenance": {"index_record_order": "prepared-file-order"},
             "builder": {"upstream_commit": kaiju_pins.COMMIT}}), encoding="utf-8")
        self.database = SimpleNamespace(
            taxonomy=self.root / "nodes.dmp", index_format=INDEX_FORMAT, protein_pack=self.root / "pack",
            replay_sources=[(self.root / "pack", "0" * 64)], manifest=self.root / "database.json",
            parts=[SimpleNamespace(part_id="p1", index=self.root / "1.fmi"),
                   SimpleNamespace(part_id="p2", index=self.root / "2.fmi")])
        self.counts = {"p1": (2, 16), "p2": (1, 9)}
        self.controller = JobController.__new__(JobController)
        self.controller._check_cancelled = lambda: None

    def reference(self):
        pack = SimpleNamespace(part_counts=lambda part: self.counts[part])
        with patch("metapool.results.packed_reference.database_packed_reference", lambda *a, **k: pack):
            return self.controller._protein_reference(self.database)

    def test_the_packed_proteins_and_the_indexes_are_of_one_build(self):
        self.assertIsNotNone(self.reference())
        self.counts["p2"] = (1, 10)         # a pack of another build: one protein longer
        with self.assertRaises(JobError) as refused:
            self.reference()
        self.assertIn("p2", str(refused.exception))

    def test_a_taxonomy_kaiju_would_read_otherwise_stops_the_job(self):
        (self.root / "nodes.dmp").write_text("1\t|\t1\t|\n 2\t|\t1\t|\n", encoding="ascii")
        with self.assertRaises(Exception) as refused:
            self.reference()
        self.assertIn("does not stand at its beginning", str(refused.exception))


class MemoryLimitTests(unittest.TestCase):
    """A RAM limit below what the database needs rejects the job before it starts."""
    setUp, tearDown, make_database, spec = JobTests.setUp, JobTests.tearDown, JobTests.make_database, JobTests.spec

    def database_pin(self, parts=1):
        self.make_database(parts)
        return SimpleNamespace(taxonomy=self.database / "nodes.dmp",
                               parts=[SimpleNamespace(index=self.database / f"part{n}.fmi") for n in range(1, parts + 1)])

    def test_part_memory_follows_the_measured_peaks(self):
        self.assertAlmostEqual(part_memory_mb(154147963, 232581542), 341.4, places=0)
        self.assertGreater(part_memory_mb(4 * 1024 ** 3, 189135644), 4 * 1024 * 1.2)
        # Greedy: sessions hold indexes only; the coordinator holds nodes.dmp once.
        one = all_parts_memory_mb([154147963], 232581542)
        three = all_parts_memory_mb([154147963] * 3, 232581542)
        self.assertAlmostEqual(three - one, 2 * session_memory_mb(154147963))
        self.assertLess(three, 3 * part_memory_mb(154147963, 232581542))

    def test_limit_below_one_part_rejects_every_mode(self):
        pin = self.database_pin()
        with patch("metapool.results.greedy_replay.part_memory_mb", return_value=8192.0):
            with self.assertRaisesRegex(JobError, "below what one database part needs \\(about 8.0 GiB\\)"):
                self.controller._resources(self.spec(memory_budget_mb=4096), pin)
            resources = self.controller._resources(self.spec(memory_budget_mb=8192), pin)
        self.assertEqual(resources["part_memory_mb"], 8192)
        self.assertIn("One database part needs about 8.0 GiB of RAM.", resources["warnings"])

    def test_an_index_read_in_place_is_named_beside_the_ram_limit(self):
        # MEM v3 and frontier v6 map the part's index; the limit no longer sees it, the planned memory does
        pin = self.database_pin()
        note = ("Kaiju reads each part's index in place from its file: the RAM limit does not count those pages "
                "(page cache), the memory planned for a part does.")
        spec = replace(self.spec(memory_budget_mb=8192), mode="mem_replay", profile=KaijuProfile())
        greedy = replace(spec, mode="greedy_replay", profile=KaijuProfile(mode="greedy"))
        with patch("metapool.results.greedy_replay.part_memory_mb", return_value=2048.0), \
                patch("metapool.results.greedy_replay.all_parts_memory_mb", return_value=2048.0):
            for job, patchset, shown in ((spec, "global-search-mem-lengths-v4", True),
                                         (spec, "global-search-mem-lengths-v3", True),
                                         (spec, "global-search-mem-lengths-v2", False),
                                         (greedy, "global-search-greedy-frontier-v7", True),
                                         (greedy, "global-search-greedy-frontier-v6", True),
                                         (greedy, "global-search-greedy-frontier-v5", False)):
                warnings = self.controller._resources(job, pin, SimpleNamespace(patchset=patchset))["warnings"]
                self.assertEqual(note in warnings, shown, patchset)
            self.assertNotIn(note, self.controller._resources(self.spec(memory_budget_mb=8192), pin)["warnings"])

    def test_a_low_limit_rejects_before_the_parts_are_hashed(self):
        # on a database of hundreds of GB the refusal must not wait for hashing.
        self.make_database(1)
        from metapool.engines.kaiju import registry
        hashed, original = [], registry._read_sha256
        def recording(path, *checks, **options):
            hashed.append(Path(path).name)
            return original(path, *checks, **options)
        with patch.object(registry, "_read_sha256", recording), \
                patch("metapool.results.greedy_replay.part_memory_mb", return_value=8192.0):
            for call in (self.controller.preflight, self.controller.create):
                with self.assertRaisesRegex(JobError, "below what one database part needs"):
                    call(self.spec(memory_budget_mb=4096))
            self.assertNotIn("part1.fmi", hashed)
            self.controller.create(self.spec(memory_budget_mb=8192))
        self.assertIn("part1.fmi", hashed)

    def test_greedy_rejects_a_large_database_that_does_not_fit(self):
        pin = self.database_pin(3)
        spec = replace(self.spec(memory_budget_mb=4096), mode="greedy_replay", profile=KaijuProfile(mode="greedy"))
        with patch("metapool.results.greedy_replay.part_memory_mb", return_value=2048.0), \
                patch("metapool.results.greedy_replay.all_parts_memory_mb", return_value=6144.0):
            # small database: parts loaded per request remain allowed
            resources = self.controller._resources(spec, pin)
            self.assertEqual(resources["all_parts_memory_mb"], 6144)
            with patch("metapool.results.greedy_replay.LOCKSTEP_MAX_INDEX_BYTES", 0):
                with self.assertRaisesRegex(JobError, "keeps every part loaded and needs about 6.0 GiB"):
                    self.controller._resources(spec, pin)
                self.controller._resources(replace(spec, memory_budget_mb=6144), pin)
                # a job created before the check resumes with its pinned limit
                resumed = self.controller._resources(spec, pin, resuming=True)
                self.assertTrue(any("needs about 6.0 GiB" in w for w in resumed["warnings"]))
                # a Greedy build without sessions would reload every part per request
                old_build = SimpleNamespace(patchset="global-search-greedy-frontier-v1")
                with self.assertRaisesRegex(JobError, "cannot keep parts loaded"):
                    self.controller._resources(replace(spec, memory_budget_mb=6144), pin, old_build)
            # MEM loads one part at a time: the same limit is enough
            self.controller._resources(replace(spec, mode="mem_replay", profile=KaijuProfile()), pin)

    def test_runtime_messages_have_russian_text(self):
        from metapool.gui.i18n import translate_runtime
        self.assertEqual(translate_runtime("One database part needs about 4.6 GiB of RAM.", "ru"),
                         "Одной части базы нужно около 4.6 GiB RAM.")
        message = ("Greedy over all parts keeps every part loaded and needs about 216.0 GiB of RAM; the limit is "
                   "4.0 GiB. Raise the limit (up to the memory given to WSL) or use MEM, which loads parts one at a time")
        self.assertTrue(translate_runtime(message, "ru").startswith("Greedy по всем частям держит все части в памяти, "
                                                                    "ему нужно около 216.0 GiB RAM; лимит — 4.0 GiB."))


if __name__ == "__main__":
    unittest.main()
