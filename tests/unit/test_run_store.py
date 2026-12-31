"""The command journal of a run (runtime/store.py)."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)
from metapool.runtime import jobs, store
from metapool.runtime.store import RunStore


class OwnerTests(unittest.TestCase):
    """A job an older version's worker holds (its record alone, no lock file of the kernel's)."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = RunStore(Path(self.temp.name))
        self.run = self.store.create({"database": {"parts": []}})
        work = self.store.paths(self.run)[1]
        (work / "active.lock").mkdir(parents=True, exist_ok=True)
        (work / "active.lock" / "owner.json").write_text(json.dumps({"pid": os.getpid(), "token": "t"}), encoding="utf-8")
        self.kernel_lock = work / "worker.lock"

    def test_a_live_owner_of_an_older_version_is_refused_every_time(self):
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                with self.assertRaisesRegex(store.JobError, "already owned"):
                    with self.store.acquire(self.run):
                        pass
                # The refusal itself must leave no lock file: made here, the next try would take this
                # runtime for one that locks jobs as this version does and pass that owner over.
                self.assertFalse(self.kernel_lock.exists())

    def test_a_record_of_a_process_that_is_gone_stops_nobody(self):
        work = self.store.paths(self.run)[1]
        (work / "active.lock" / "owner.json").write_text(json.dumps({"pid": 0x7FFFFFFF, "token": "t"}), encoding="utf-8")
        with patch.object(store, "process_alive", return_value=False):
            with self.store.acquire(self.run):
                pass


class FolderTests(unittest.TestCase):
    def test_a_link_in_place_of_an_analysis_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            runs = RunStore(Path(folder))
            theirs = runs.create({"database": {"parts": []}})
            for number, root in enumerate((runs.runs_root, runs.work_root)):
                alias = f"20261201-10000{number}-a1a5a1a5a1a5"
                root.mkdir(exist_ok=True)
                (root / theirs).mkdir(exist_ok=True)
                try:
                    os.symlink(root / theirs, root / alias, target_is_directory=True)
                except (OSError, NotImplementedError) as error:
                    self.skipTest(f"no symbolic links here: {error}")
                with self.subTest(root=root.name), self.assertRaisesRegex(store.JobError, "is a link, not a folder of its own"):
                    runs.paths(alias)
            self.assertEqual([path.name for path in runs.paths(theirs)], [theirs, theirs])


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = RunStore(self.root)
        self.run = self.store.create({"database": {"parts": []}})
        self.journal = self.store.paths(self.run)[0] / "commands.jsonl"
        self.enterContext(patch.object(store, "_journal_synced", None))

    def records(self) -> list[dict]:
        return [json.loads(line) for line in self.journal.read_text(encoding="utf-8").splitlines()]

    def test_every_line_is_written_at_once_and_the_disk_waited_for_once_a_second(self):
        now, synced = [100.0], []
        with patch.object(store.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(store.os, "fsync", side_effect=lambda descriptor: synced.append(len(self.records()))):
            for moment in (100.0, 100.2, 100.9, 101.0, 101.5, 102.1):
                now[0] = moment
                self.store.append_command(self.run, {"moment": moment})
                self.assertEqual(self.records()[-1]["moment"], moment)  # whoever reads it has the line now
            self.assertEqual(synced, [1, 4, 6])
            other = self.store.create({"database": {"parts": []}})  # another run: its first line at once
            synced.clear()
            with patch.object(self, "journal", self.store.paths(other)[0] / "commands.jsonl"):
                self.store.append_command(other, {"moment": 0})
            self.assertEqual(synced, [1])

    def test_a_journal_torn_by_a_kill_keeps_the_records_around_the_tear(self):
        """A run killed as it wrote can leave the journal ending inside a record. Joined by the next line, both
        would be lost to whoever reads the journal (the run log of the saved folder). The owner of the run ends
        such a tail as it takes the run, and nobody else: the helpers of a job append to the journal while it
        runs, and a newline put there from outside could land inside a line of theirs."""
        self.store.append_command(self.run, {"moment": 1})
        with self.journal.open("ab") as stream:
            stream.write(b'{"moment": 2, "argv')   # killed here: no newline of its own
        with self.store.acquire(self.run):       # the owner takes the run again (a resume)
            self.store.append_command(self.run, {"moment": 3})
            self.store.append_command(self.run, {"moment": 4})
        lines = self.journal.read_bytes().splitlines()
        self.assertEqual(len(lines), 4)
        self.assertEqual([json.loads(line)["moment"] for line in lines if line.endswith(b"}")], [1, 3, 4])
        self.assertFalse(self.store.end_torn_journal(self.run))      # a journal that ends whole is left alone

    def test_a_line_of_a_helper_never_ends_the_tail_of_another_writer(self):
        """The helpers of a job append to the journal as it runs, and the end of a file they are appending to is
        seen page by page on Linux: a newline put there from outside could land inside a line of theirs."""
        other = self.store.create({"database": {"parts": []}})
        journal = self.store.paths(other)[0] / "commands.jsonl"
        with journal.open("ab") as stream:
            stream.write(b'{"moment": 1, "argv')
        self.store.append_command(other, {"moment": 2})
        self.assertEqual(len(journal.read_bytes().splitlines()), 1)   # joined, as a reader of the journal sees
        self.assertTrue(self.store.end_torn_journal(other) is False)  # it ends whole now, so there is nothing to do

    @unittest.skipUnless(sys.platform == "linux", "Windows appends for one process at a time; helpers are Linux's")
    def test_processes_of_one_job_do_not_mix_their_lines(self):
        # helpers write their programs' lines themselves: one write(2) to the end of the file for each line
        code = ("import sys; sys.path.insert(0, sys.argv[1])\n"
                "from metapool.runtime.store import RunStore\n"
                "store = RunStore(sys.argv[2])\n"
                "for number in range(60): store.append_command(sys.argv[3], {'who': sys.argv[4], 'number': number, "
                "'argv': [sys.argv[4] * 20000]})\n")
        source = str(Path(store.__file__).resolve().parents[2])
        processes = [subprocess.Popen([sys.executable, "-B", "-c", code, source, str(self.root), self.run, letter])
                     for letter in "abcdef"]
        self.assertEqual([process.wait(timeout=120) for process in processes], [0] * 6)
        records = self.records()
        self.assertEqual(len(records), 360)
        for letter in "abcdef":
            ours = [record for record in records if record["who"] == letter]
            self.assertEqual([record["number"] for record in ours], list(range(60)))
            self.assertTrue(all(record["argv"] == [letter * 20000] for record in ours))

    def test_the_memory_of_a_job_with_helpers_is_never_said_too_small(self):
        # each helper sees its own programs only: as if all of them held as much
        for at_once, expected in ((1, 500.0), (4, 2000.0)):
            runner = jobs._LoggedRunner(self.store, self.run, at_once=at_once)
            self.assertIsNone(runner._job_peak_mb())
            runner.peak_total_mb = 500.0
            runner.record_session({"argv": ["x"]})
            self.assertEqual(self.records()[-1]["sampled_job_peak_mb"], expected)


if __name__ == "__main__":
    unittest.main()
