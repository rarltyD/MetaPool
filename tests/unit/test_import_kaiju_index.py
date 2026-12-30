"""scripts/import_kaiju_index.py refuses what the database list would refuse before it copies ~200 GB."""
import contextlib
import importlib.util
import io
from pathlib import Path
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from metapool.database.format import MAKEDB_LETTERS, OWN_LETTERS
from metapool.kaiju_pins import INDEX_FORMAT
from metapool.platform.disk import Room

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("import_kaiju_index", ROOT / "scripts/import_kaiju_index.py")
script = importlib.util.module_from_spec(spec)
with mock.patch.object(sys, "path", list(sys.path)):
    spec.loader.exec_module(script)


def header(length, records=2, letters=MAKEDB_LETTERS):
    return struct.pack("<qii", length, records, len(letters)) + letters


class ImportIndexTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.fmi = self.root / "kaiju_db.fmi"
        (self.root / "runtime/databases").mkdir(parents=True)
        for name in ("nodes.dmp", "names.dmp"):
            (self.root / name).write_text("1\t|\t1\t|\n", encoding="utf-8")

    def run_script(self, db_id="whole", room=10**15, available=10**6, mpfmi=None):
        """mpfmi: what the tool that adds up the sections says of the index (its exit status and message)."""
        tool = self.root / "mpfmi"
        if mpfmi is not None:
            tool.write_bytes(b"")
        registry = mock.Mock()
        registry.return_value.pin.return_value = SimpleNamespace(index_format=INDEX_FORMAT)
        argv = ["import_kaiju_index.py", "--fmi", str(self.fmi), "--nodes", str(self.root / "nodes.dmp"), "--names",
                str(self.root / "names.dmp"), "--db-id", db_id, "--runtime", str(self.root / "runtime")]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(script, "EngineRegistry", registry), \
                mock.patch.object(script, "planning_room", lambda path: Room(room, 10**15, room, "G:")), \
                mock.patch.object(script, "mem_available_gb", lambda: available), \
                mock.patch.object(script, "MPFMI", tool), \
                mock.patch.object(script.subprocess, "run", return_value=SimpleNamespace(
                    returncode=(mpfmi or (0,))[0], stdout="", stderr=(mpfmi or (0, ""))[1])), \
                mock.patch.object(script, "copy_hashed", side_effect=AssertionError("copied")), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises((SystemExit, AssertionError)) as stopped:
                script.main()
        self.assertEqual(list((self.root / "runtime/databases").iterdir()), [])
        return str(stopped.exception)

    def test_both_kinds_of_index_get_as_far_as_the_copy(self):
        for letters in (MAKEDB_LETTERS, OWN_LETTERS):
            self.fmi.write_bytes(header(1000, letters=letters))
            self.assertEqual(self.run_script(), "copied")

    def test_nothing_is_copied_of_what_the_database_list_would_refuse(self):
        self.fmi.write_bytes(header(1000, letters=b"*ACGTN"))
        self.assertIn("not a supported protein index", self.run_script())
        self.fmi.write_bytes(b"not an index")
        self.assertIn("Truncated", self.run_script())
        self.fmi.write_bytes(header(65536 + 65408, letters=MAKEDB_LETTERS))
        refused = self.run_script()
        self.assertIn("counts the last letter of the alphabet wrongly", refused)
        self.assertIn("nr_euk_from_fmi.py", refused)
        self.fmi.write_bytes(header(1000))
        self.assertIn("--db-id 'a b'", self.run_script(db_id="a b"))
        self.fmi.unlink()
        self.assertIn("cannot be used", self.run_script())

    def test_an_index_cut_short_is_refused_before_the_copy(self):
        self.fmi.write_bytes(header(1000))
        self.assertEqual(self.run_script(mpfmi=(0, "")), "copied")
        refused = self.run_script(mpfmi=(1, "mpfmi: index file size differs from its layout\n"))
        self.assertIn("is not a whole Kaiju index: mpfmi: index file size differs from its layout", refused)

    def test_a_small_index_is_asked_for_the_proteins_it_has(self):
        """4,000 were asked of an index of 1,000, and it could not be taken."""
        for records, count in ((1000, 1000), (10_000, 4000)):
            self.fmi.write_bytes(header(10**6, records=records))
            (self.root / "probe-proteins.faa").write_text(">1_9\nMKY\n", encoding="ascii")
            with self.subTest(records=records), mock.patch.object(script.subprocess, "run") as run:
                self.assertEqual(list(script.index_proteins(self.fmi, self.root)), ["MKY"])
            command = run.call_args.args[0]
            self.assertEqual(command[command.index("--count") + 1], str(count))

    def test_the_drive_under_the_linux_disk_is_asked_too(self):
        self.fmi.write_bytes(header(1000) + bytes(10**6))
        refused = self.run_script(room=10**6)
        self.assertIn("Not enough disk", refused)
        self.assertIn("drive G:", refused)


if __name__ == "__main__":
    unittest.main()
