"""MEM v2 job wiring: engine choice in the window and resume of folded stages."""
import hashlib
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from metapool.core.models import KaijuProfile
from metapool.engines.kaiju.adapter import index_in_place
from metapool.gui import i18n
from metapool.gui.app import auto_build
from metapool.runtime import mem_v2_jobs, read_ahead
from metapool.runtime.mem_v2_jobs import _last_done, single_pass_supported
from metapool.runtime.store import JobError

LINE = b"10:00:00 Start classification using 1 threads.\n"  # kaiju.cpp -v, once the index is loaded
UPSTREAM = "1.10.3-upstream-linux-ubuntu24-v1"
OBSERVER = "1.10.3-mem-observer-v2-linux-ubuntu24-v1"
LENGTHS = "1.10.3-mem-lengths-v1-linux-ubuntu24-v1"
SINGLE = "1.10.3-mem-lengths-v2-linux-ubuntu24-v1"
IN_PLACE = "1.10.3-mem-lengths-v3-linux-ubuntu24-v1"
LAST_CHECKPOINT = "1.10.3-mem-lengths-v4-linux-ubuntu24-v3"


class AutoBuildTests(unittest.TestCase):
    def setUp(self):
        i18n.set_language("ru")

    def test_mem_over_parts_is_mem_v2_only(self):
        engines = {UPSTREAM: {}, OBSERVER: {"patchset": "global-search-mem-observer-v2"},
                   LENGTHS: {"patchset": "global-search-mem-lengths-v1"}}
        self.assertEqual(auto_build(engines, 3, "mem", {"upstream": UPSTREAM}), (LENGTHS, "mem_replay"))
        # A runtime with only the removed MEM v1 observer build is refused, not used.
        older = {UPSTREAM: {}, OBSERVER: {"patchset": "global-search-mem-observer-v2"}}
        with self.assertRaisesRegex(ValueError, "Linux"):
            auto_build(older, 3, "mem", {"upstream": UPSTREAM})
        self.assertEqual(auto_build(engines, 1, "mem", {"upstream": UPSTREAM}), (UPSTREAM, "monolithic"))

    def test_the_single_pass_build_comes_first(self):
        # whatever the catalogue's order, the v2 lengths build (one pass per part) is chosen
        engines = {UPSTREAM: {}, LENGTHS: {"patchset": "global-search-mem-lengths-v1"},
                   SINGLE: {"patchset": "global-search-mem-lengths-v2"}}
        self.assertEqual(auto_build(engines, 3, "mem", {"upstream": UPSTREAM}), (SINGLE, "mem_replay"))
        reverse = dict(reversed(list(engines.items())))
        self.assertEqual(auto_build(reverse, 3, "mem", {"upstream": UPSTREAM}), (SINGLE, "mem_replay"))

    def test_the_in_place_build_comes_first(self):
        # the v3 lengths build (the single pass over the index read in place) before v2 and v1; v4 before it
        engines = {UPSTREAM: {}, LENGTHS: {"patchset": "global-search-mem-lengths-v1"},
                   SINGLE: {"patchset": "global-search-mem-lengths-v2"},
                   IN_PLACE: {"patchset": "global-search-mem-lengths-v3"}}
        for catalogue in (engines, dict(reversed(list(engines.items())))):
            self.assertEqual(auto_build(catalogue, 3, "mem", {"upstream": UPSTREAM}), (IN_PLACE, "mem_replay"))
        engines[LAST_CHECKPOINT] = {"patchset": "global-search-mem-lengths-v4"}
        for catalogue in (engines, dict(reversed(list(engines.items())))):
            self.assertEqual(auto_build(catalogue, 3, "mem", {"upstream": UPSTREAM}), (LAST_CHECKPOINT, "mem_replay"))

    def test_only_the_v3_and_v4_lengths_builds_read_in_place(self):
        # the adapter's index_in_place, which the release of a finished part's pages follows
        for patchset, expected in (("global-search-mem-lengths-v4", True),
                                   ("global-search-mem-lengths-v3", True), ("global-search-mem-lengths-v2", False),
                                   ("global-search-mem-lengths-v1", False), (None, False),
                                   ("global-search-greedy-frontier-v7", True),
                                   ("global-search-greedy-frontier-v6", True),
                                   ("global-search-greedy-frontier-v5", False)):
            with self.subTest(patchset=patchset):
                self.assertEqual(index_in_place(SimpleNamespace(patchset=patchset)), expected)

    def test_the_single_pass_needs_both_the_engine_and_mpmem_v5_or_later(self):
        v3 = SimpleNamespace(patchset="global-search-mem-lengths-v3")
        self.assertTrue(single_pass_supported(SimpleNamespace(patchset="global-search-mem-lengths-v4"),
                                              SimpleNamespace(root=Path("/t/mpmem-v6-linux-ubuntu24-v1"))))
        v2 = SimpleNamespace(patchset="global-search-mem-lengths-v2")
        v1 = SimpleNamespace(patchset="global-search-mem-lengths-v1")
        v5 = SimpleNamespace(root=Path("/t/mpmem-v5-linux-ubuntu24-v1"))
        v4 = SimpleNamespace(root=Path("/t/mpmem-v4-linux-ubuntu24-v1"))
        v6 = SimpleNamespace(root=Path("/t/mpmem-v6-linux-ubuntu24-v1"))
        v7 = SimpleNamespace(root=Path("/t/mpmem-v7-linux-ubuntu24-v2"))
        self.assertTrue(single_pass_supported(v3, v7))
        self.assertFalse(single_pass_supported(v1, v7))
        self.assertTrue(single_pass_supported(v2, v5))
        self.assertTrue(single_pass_supported(v3, v6))
        self.assertFalse(single_pass_supported(v1, v6))
        self.assertTrue(single_pass_supported(v3, v5))  # v2's rows over the index read in place
        self.assertFalse(single_pass_supported(v1, v5))  # the v1 build has no -Y
        self.assertFalse(single_pass_supported(v2, v4))  # older mpmem: the two passes, which v2 also runs
        self.assertFalse(single_pass_supported(v2, None))


class ResumeTests(unittest.TestCase):
    def test_only_the_last_checkpoint_counts(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            self.assertEqual(_last_done(folder, "pass1", 3), 0)
            (folder / "pass1.000001.json").write_text("{}")
            (folder / "pass1.000002.json").write_text("{}")
            self.assertEqual(_last_done(folder, "pass1", 3), 2)
            self.assertEqual(_last_done(folder, "pass2", 3), 0)

    def test_a_checkpoint_gone_between_the_two_looks_stops_the_job(self):
        """Taken for «no part done», the pass would start at the next part and fold it as the first one, and
        every part before it would be left out of the answer."""
        from metapool.runtime.mem_v2_jobs import _done
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            with self.assertRaises(OSError):
                _done(None, folder / "pass1.000001.json", "p1", "state", folder / "state.000001.bin")


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class FakeRunner:
    """mpmem's commands done in Python: a state is the list of parts folded so far."""

    def __init__(self, log):
        self.log = log

    def run(self, argv, cwd=None, stdout=None, stderr=None, timeout=None):
        command, options = argv[1], dict(zip(argv[2::2], argv[3::2]))
        self.log.append(command)
        if command == "single-fold":
            before = json.loads(Path(options["--state"]).read_text()) if "--state" in options else []
            Path(options["--out"]).write_text(json.dumps(before + [int(options["--part"])]))
        elif command == "single-decide":
            folded = json.loads(Path(options["--state"]).read_text())
            Path(options["--decisions"]).write_text(json.dumps(folded))
            Path(options["--listing"]).write_text("listing")
        elif command == "answer":
            Path(options["--out"]).write_text(Path(options["--decisions"]).read_text())
        elif command == "fold":  # the two passes
            assert options["--objects"] == "1"  # a pass 1 cut after a whole object is refused
            before = json.loads(Path(options["--state"]).read_text()) if "--state" in options else []
            Path(options["--out"]).write_text(json.dumps(before + [Path(options["--pass1"]).read_text()]))
        elif command == "decide":
            Path(options["--decisions"]).write_text(Path(options["--state"]).read_text())
            Path(options["--requests"]).write_text("requests")
        elif command == "collect":
            before = json.loads(Path(options["--listing"]).read_text()) if "--listing" in options else []
            Path(options["--out"]).write_text(json.dumps(before + [int(options["--part"])]))
        else:
            raise AssertionError("unexpected mpmem command " + command)


class FakeAdapter:
    def __init__(self, log, fail_at=None):
        self.engine = SimpleNamespace(patchset="global-search-mem-lengths-v2")
        self.runner = FakeRunner(log)
        self.log, self.fail_at = log, fail_at

    def run_partition(self, *, index, nodes, reads, output, profile, log_prefix, reads2=None, mem_v2_pass=None):
        assert mem_v2_pass == "single"
        self.log.append(("search", Path(index).name))
        if Path(index).name == self.fail_at:
            raise JobError("simulated stop")
        Path(output).write_text("rows")


def announce(log_prefix, index, record) -> None:
    """Kaiju's -v line in the part's stderr log; then wait until the read-ahead has noted the part (not the last)."""
    Path(f"{log_prefix}.stderr.log").write_bytes(LINE)
    number = int(Path(index).stem[-4:])
    deadline = time.monotonic() + 60
    while number < 3 and not (record.exists() and f'"part": {number},' in record.read_text()):
        if time.monotonic() > deadline:
            raise AssertionError(f"part {number}: no read-ahead noted")
        time.sleep(0.005)


class AnnouncingAdapter(FakeAdapter):
    """The single pass with Kaiju's -v line: the search lasts until the read-ahead has noted the part."""

    def __init__(self, log, record):
        super().__init__(log)
        self.record = record

    def run_partition(self, *, index, nodes, reads, output, profile, log_prefix, reads2=None, mem_v2_pass=None):
        announce(log_prefix, index, self.record)
        super().run_partition(index=index, nodes=nodes, reads=reads, output=output, profile=profile,
                              log_prefix=log_prefix, reads2=reads2, mem_v2_pass=mem_v2_pass)


class TwoPassAdapter:
    """The two passes of an older engine: kaiju -W (with the -v line) per part, then kaiju -Q (which writes none)."""

    def __init__(self, log, record):
        self.engine = SimpleNamespace(patchset="global-search-mem-lengths-v1")
        self.runner = FakeRunner(log)
        self.log, self.record = log, record

    def run_partition(self, *, index, nodes, reads, output, profile, log_prefix, reads2=None, mem_v2_pass=None):
        assert mem_v2_pass in ("lengths", "listing")
        self.log.append((mem_v2_pass, Path(index).name))
        if mem_v2_pass == "lengths":
            announce(log_prefix, index, self.record)
        Path(output).write_text(f"{mem_v2_pass} {Path(index).stem}")


class FakeController:
    def __init__(self, root, package):
        self.mem_v2 = package
        self.root = root
        self.messages = []

    def _protein_reference(self, database):
        return SimpleNamespace(folder=self.root / "pack")

    def _check_cancelled(self):
        pass

    def _disk_check(self, work):
        pass

    def _emit(self, run_id, state, completed, message):
        self.messages.append(message)

    @staticmethod
    def _file_pin(path):
        path = Path(path).resolve()
        return {"path": str(path), "sha256": digest(path), "size_bytes": path.stat().st_size}

    @staticmethod
    def _verify_file(pin, label):
        path = Path(pin["path"])
        if not path.is_file() or path.stat().st_size != pin["size_bytes"] or digest(path) != pin["sha256"]:
            raise JobError(f"Pinned {label} changed or is missing")


class SinglePassJobTests(unittest.TestCase):
    """mem_v2_jobs' single pass: the order of stages, resume, and what is never trusted."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.root, self.work, self.run_folder = root, root / "work", root / "run"
        for folder in (self.work, self.run_folder / "logs", root / "pack", root / "db"):
            folder.mkdir(parents=True)
        package = SimpleNamespace(root=root / "mpmem-v5-linux-ubuntu24-v1", verify=lambda: None)
        self.controller = FakeController(root, package)
        parts = []
        for number in (1, 2, 3):
            index = root / "db" / f"part{number:04d}.fmi"
            index.write_bytes(b"index %d" % number)
            parts.append(SimpleNamespace(part_id=f"part{number:04d}", index=index, sha256=digest(index)))
        (root / "db" / "nodes.dmp").write_text("1\t|\t1\t|\n")
        self.database = SimpleNamespace(parts=parts, taxonomy=root / "db" / "nodes.dmp")
        self.spec = SimpleNamespace(profile=KaijuProfile(mode="mem", threads=1), memory_budget_mb=65536)
        reads = root / "reads.fna"
        reads.write_text(">mp000000000001\nACGT\n")
        self.prepared = {"objects": 1, "files": {"reads1": {"path": str(reads)}}}

    def tearDown(self):
        self.temporary.cleanup()

    def job(self, log, fail_at=None):
        adapter = FakeAdapter(log, fail_at)
        return mem_v2_jobs.run_mem_v2(self.controller, "run", self.run_folder, self.work, self.spec, self.database,
                                      adapter, self.prepared)

    def searched(self, log):
        return [entry[1] for entry in log if isinstance(entry, tuple)]

    def test_one_pass_then_decide_and_answer(self):
        log = []
        result = self.job(log)
        self.assertEqual(self.searched(log), ["part0001.fmi", "part0002.fmi", "part0003.fmi"])
        self.assertEqual([entry for entry in log if isinstance(entry, str)],
                         ["single-fold"] * 3 + ["single-decide", "answer"])
        self.assertEqual(json.loads(result.read_text()), [0, 1, 2])
        folder = self.work / "mem-single"
        self.assertEqual(sorted(p.name for p in folder.glob("state.*.bin")), ["state.000003.bin"])  # earlier ones removed
        self.assertFalse(list(folder.glob("pass1.*.tsv")))  # each part's rows removed once folded

    def test_the_next_part_is_read_while_a_part_is_searched(self):
        # once a part's Kaiju has said its index is loaded, the next part's index is read (one at a time here)
        log, record = [], self.run_folder / "logs" / "mem2-read-ahead.jsonl"
        with mock.patch.object(read_ahead, "free_memory", lambda: 1 << 50), \
                mock.patch.object(read_ahead, "POLL_SECONDS", 0.005):
            result = mem_v2_jobs.run_mem_v2(self.controller, "run", self.run_folder, self.work, self.spec,
                                            self.database, AnnouncingAdapter(log, record), self.prepared)
        lines = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([(line["stage"], line["part"], line["next"], line["read"], line["read_bytes"])
                          for line in lines], [("pass1", 1, 2, True, 7), ("pass1", 2, 3, True, 7)])
        self.assertEqual(self.searched(log), ["part0001.fmi", "part0002.fmi", "part0003.fmi"])
        self.assertEqual(json.loads(result.read_text()), [0, 1, 2])

    def test_an_in_place_engine_keeps_its_pages_and_a_finished_part_goes(self):
        # the v3 build maps its part: its pages are its index, never dropped while it searches; once a
        # part's search has ended its pages go, the last part's too, when the database does not fit in memory
        log, record, dropped = [], self.run_folder / "logs" / "mem2-read-ahead.jsonl", []
        adapter = AnnouncingAdapter(log, record)
        adapter.engine = SimpleNamespace(patchset="global-search-mem-lengths-v3")
        adapter.index_in_place = index_in_place(adapter.engine)  # the adapter's own rule
        self.assertTrue(adapter.index_in_place)
        with mock.patch.object(read_ahead, "free_memory", lambda: 1 << 50), \
                mock.patch.object(read_ahead, "total_memory", lambda: 1), \
                mock.patch.object(read_ahead, "drop_pages", lambda path: dropped.append(Path(path).name) or True), \
                mock.patch.object(read_ahead, "resident_share", lambda path: 0.0), \
                mock.patch.object(read_ahead, "POLL_SECONDS", 0.005):
            result = mem_v2_jobs.run_mem_v2(self.controller, "run", self.run_folder, self.work, self.spec,
                                            self.database, adapter, self.prepared)
        lines = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([(line["part"], line["next"], line["in_place"], line["read"]) for line in lines
                          if "next" in line], [(1, 2, True, True), (2, 3, True, True)])
        self.assertFalse([line for line in lines if "own_pages_dropped" in line])
        self.assertEqual(sorted((line["part"], line["released"]) for line in lines if "released" in line),
                         [(1, True), (2, True), (3, True)])
        self.assertEqual(dropped, ["part0001.fmi", "part0002.fmi", "part0003.fmi"])  # each once its search ended
        self.assertEqual(json.loads(result.read_text()), [0, 1, 2])

    def test_an_in_place_engine_keeps_a_database_that_fits(self):
        log, record, dropped = [], self.run_folder / "logs" / "mem2-read-ahead.jsonl", []
        adapter = AnnouncingAdapter(log, record)
        adapter.engine = SimpleNamespace(patchset="global-search-mem-lengths-v3")
        adapter.index_in_place = index_in_place(adapter.engine)  # the adapter's own rule
        self.assertTrue(adapter.index_in_place)
        with mock.patch.object(read_ahead, "free_memory", lambda: 1 << 50), \
                mock.patch.object(read_ahead, "total_memory", lambda: 1 << 50), \
                mock.patch.object(read_ahead, "drop_pages", lambda path: dropped.append(Path(path).name) or True), \
                mock.patch.object(read_ahead, "resident_share", lambda path: 0.0), \
                mock.patch.object(read_ahead, "POLL_SECONDS", 0.005):
            mem_v2_jobs.run_mem_v2(self.controller, "run", self.run_folder, self.work, self.spec,
                                   self.database, adapter, self.prepared)
        lines = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(dropped, [])
        self.assertEqual([(line["part"], line["in_place"]) for line in lines], [(1, True), (2, True)])

    def test_the_two_passes_read_ahead_in_pass_1_only(self):
        # an engine without the single pass: pass 1 (kaiju -W) reads ahead; pass 2 (kaiju -Q) writes no line
        log, record = [], self.run_folder / "logs" / "mem2-read-ahead.jsonl"
        with mock.patch.object(read_ahead, "free_memory", lambda: 1 << 50), \
                mock.patch.object(read_ahead, "POLL_SECONDS", 0.005):
            result = mem_v2_jobs.run_mem_v2(self.controller, "run", self.run_folder, self.work, self.spec,
                                            self.database, TwoPassAdapter(log, record), self.prepared)
        self.assertEqual([entry for entry in log if isinstance(entry, tuple)],
                         [("lengths", f"part000{n}.fmi") for n in (1, 2, 3)]
                         + [("listing", f"part000{n}.fmi") for n in (1, 2, 3)])
        self.assertEqual([entry for entry in log if isinstance(entry, str)],
                         ["fold"] * 3 + ["decide"] + ["collect"] * 3 + ["answer"])
        lines = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([(line["stage"], line["part"], line["read"]) for line in lines],
                         [("pass1", 1, True), ("pass1", 2, True)])
        self.assertEqual(json.loads(result.read_text()), ["lengths part0001", "lengths part0002", "lengths part0003"])

    def test_the_two_passes_of_an_in_place_engine_release_in_both(self):
        # the v3 build beside an mpmem older than v5 takes the two passes; a part's pages go once
        # its search has ended in pass 2 too (kaiju -Q writes no -v line: nothing is read ahead there)
        log, record, dropped = [], self.run_folder / "logs" / "mem2-read-ahead.jsonl", []
        adapter = TwoPassAdapter(log, record)
        adapter.engine = SimpleNamespace(patchset="global-search-mem-lengths-v3")
        adapter.index_in_place = index_in_place(adapter.engine)
        self.controller.mem_v2 = SimpleNamespace(root=self.root / "mpmem-v4-linux-ubuntu24-v1", verify=lambda: None)
        with mock.patch.object(read_ahead, "free_memory", lambda: 1 << 50), \
                mock.patch.object(read_ahead, "total_memory", lambda: 1), \
                mock.patch.object(read_ahead, "drop_pages", lambda path: dropped.append(Path(path).name) or True), \
                mock.patch.object(read_ahead, "resident_share", lambda path: 0.0), \
                mock.patch.object(read_ahead, "POLL_SECONDS", 0.005):
            result = mem_v2_jobs.run_mem_v2(self.controller, "run", self.run_folder, self.work, self.spec,
                                            self.database, adapter, self.prepared)
        self.assertEqual([entry for entry in log if isinstance(entry, tuple)],
                         [("lengths", f"part000{n}.fmi") for n in (1, 2, 3)]
                         + [("listing", f"part000{n}.fmi") for n in (1, 2, 3)])
        lines = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([(line["part"], line["next"]) for line in lines if "next" in line], [(1, 2), (2, 3)])
        self.assertEqual(sorted((line["stage"], line["part"]) for line in lines if line.get("released")),
                         [("pass1", 1), ("pass1", 2), ("pass1", 3), ("pass2", 1), ("pass2", 2), ("pass2", 3)])
        self.assertEqual(dropped, ["part0001.fmi", "part0002.fmi", "part0003.fmi"] * 2)
        self.assertEqual(json.loads(result.read_text()), ["lengths part0001", "lengths part0002", "lengths part0003"])

    def test_a_stopped_job_continues_after_its_last_fold(self):
        with self.assertRaisesRegex(JobError, "simulated stop"):
            self.job([], fail_at="part0003.fmi")
        log = []
        result = self.job(log)
        self.assertEqual(self.searched(log), ["part0003.fmi"])
        self.assertEqual(json.loads(result.read_text()), [0, 1, 2])

    def test_a_damaged_state_starts_the_pass_again(self):
        with self.assertRaisesRegex(JobError, "simulated stop"):
            self.job([], fail_at="part0003.fmi")
        state = self.work / "mem-single" / "state.000002.bin"
        state.write_text(json.dumps([0, 5]))  # the same size, other bytes: not the folded state
        log = []
        result = self.job(log)
        self.assertEqual(self.searched(log), ["part0001.fmi", "part0002.fmi", "part0003.fmi"])
        self.assertEqual(json.loads(result.read_text()), [0, 1, 2])

    def test_a_damaged_checkpoint_removes_the_passs_own_files_only(self):
        # every plain file of the folder went, whoever had put it there
        with self.assertRaisesRegex(JobError, "simulated stop"):
            self.job([], fail_at="part0003.fmi")
        folder = self.work / "mem-single"
        (folder / "state.000002.bin").unlink()
        others = ("notes.txt", "state.000002.bin.copy", "my.listing.bin", "pass1.tsv")
        for name in others:
            (folder / name).write_text("kept")
        seen = []

        def looks(pin, label):
            seen.append(label)
            return FakeController._verify_file(pin, label)
        self.controller._verify_file = looks
        self.job([])
        self.assertEqual(seen[0], "MEM v2 state after part part0002")
        for name in others:
            self.assertEqual((folder / name).read_text(), "kept", name)

    def test_a_checkpoint_of_another_job_is_not_this_jobs(self):
        # its pin named the other job's state, which is whole, while the state here was read unchecked
        with self.assertRaisesRegex(JobError, "simulated stop"):
            self.job([], fail_at="part0003.fmi")
        folder = self.work / "mem-single"
        elsewhere = self.root / "other-job"
        elsewhere.mkdir()
        (elsewhere / "state.000002.bin").write_text((folder / "state.000002.bin").read_text())
        checkpoint = json.loads((folder / "pass1.000002.json").read_text())
        checkpoint["state"] = FakeController._file_pin(elsewhere / "state.000002.bin")
        (folder / "pass1.000002.json").write_text(json.dumps(checkpoint))
        (folder / "state.000002.bin").write_text(json.dumps([0, 7]))  # never looked at
        log = []
        result = self.job(log)
        self.assertEqual(self.searched(log), ["part0001.fmi", "part0002.fmi", "part0003.fmi"])
        self.assertEqual(json.loads(result.read_text()), [0, 1, 2])
        self.assertTrue((elsewhere / "state.000002.bin").is_file())
        # the decisions likewise: a whole file of another job behind the mark is decided again
        mark = json.loads((folder / "decide.json").read_text())
        (elsewhere / "listing.bin").write_text("listing")
        mark["listing"] = FakeController._file_pin(elsewhere / "listing.bin")
        (folder / "decide.json").write_text(json.dumps(mark))
        log = []
        self.job(log)
        self.assertIn("single-decide", log)

    def test_a_missing_state_starts_the_pass_again(self):
        with self.assertRaisesRegex(JobError, "simulated stop"):
            self.job([], fail_at="part0003.fmi")
        (self.work / "mem-single" / "state.000002.bin").unlink()
        log = []
        self.job(log)
        self.assertEqual(self.searched(log), ["part0001.fmi", "part0002.fmi", "part0003.fmi"])

    def test_a_read_error_stops_the_job_and_keeps_the_folded_parts(self):
        # an OSError while the state is checked is no proof of damage; the next resume tries again
        with self.assertRaisesRegex(JobError, "simulated stop"):
            self.job([], fail_at="part0003.fmi")

        def unreadable(pin, label):
            raise OSError(5, "Input/output error")
        self.controller._verify_file = unreadable
        with self.assertRaises(OSError):
            self.job([])
        folder = self.work / "mem-single"
        self.assertTrue((folder / "state.000002.bin").is_file())
        self.assertTrue((folder / "pass1.000002.json").is_file())
        del self.controller._verify_file
        log = []
        result = self.job(log)
        self.assertEqual(self.searched(log), ["part0003.fmi"])
        self.assertEqual(json.loads(result.read_text()), [0, 1, 2])

    def test_what_mpmem_refuses_is_said_in_its_own_words(self):
        """mpmem says why it refuses (a place that is not the protein's, a word of too many places, a file cut):
        the window gets those words, not only an exit status."""
        import subprocess as sp
        log = []
        adapter = FakeAdapter(log, None)
        run = adapter.runner.run

        def refuse(argv, cwd=None, stdout=None, stderr=None, timeout=None):
            if argv[1] == "single-fold":
                Path(stderr).write_text("mpmem: part p2: suffix 7 is not this protein's\n", encoding="utf-8")
                raise sp.CalledProcessError(1, argv)
            return run(argv, cwd=cwd, stdout=stdout, stderr=stderr, timeout=timeout)

        adapter.runner.run = refuse
        with self.assertRaisesRegex(JobError, "suffix 7 is not this protein's"):
            mem_v2_jobs.run_mem_v2(self.controller, "run", self.run_folder, self.work, self.spec, self.database,
                                   adapter, self.prepared)

    def test_a_checkpoint_that_is_no_record_starts_the_pass_again(self):
        with self.assertRaisesRegex(JobError, "simulated stop"):
            self.job([], fail_at="part0003.fmi")
        (self.work / "mem-single" / "pass1.000002.json").write_text("[]")  # valid JSON, not a checkpoint
        log = []
        result = self.job(log)
        self.assertEqual(self.searched(log), ["part0001.fmi", "part0002.fmi", "part0003.fmi"])
        self.assertEqual(json.loads(result.read_text()), [0, 1, 2])

    def test_an_empty_decide_record_is_decided_again(self):
        # `{}` (or any value that is not this state's record) skipped both the check and the decision
        self.job([])
        folder = self.work / "mem-single"
        for value in ("{}", "[]", "false", "0", '{"protocol": "kaiju-mem-lengths-v2"}'):
            (folder / "decide.json").write_text(value)
            (folder / "listing.bin").write_text("damaged")
            log = []
            result = self.job(log)
            self.assertEqual([entry for entry in log if isinstance(entry, str)], ["single-decide", "answer"], value)
            self.assertEqual((folder / "listing.bin").read_text(), "listing")
            self.assertEqual(json.loads(result.read_text()), [0, 1, 2])

    def test_decisions_of_another_state_are_made_again(self):
        self.job([])
        folder = self.work / "mem-single"
        mark = json.loads((folder / "decide.json").read_text())
        log = []
        self.job(log)  # all parts folded, the same state: the decisions are reused
        self.assertEqual([entry for entry in log if isinstance(entry, str)], ["answer"])
        mark["state"]["sha256"] = "0" * 64  # as if the state had been folded again
        (folder / "decide.json").write_text(json.dumps(mark))
        log = []
        self.job(log)
        self.assertEqual([entry for entry in log if isinstance(entry, str)], ["single-decide", "answer"])


if __name__ == "__main__":
    unittest.main()
