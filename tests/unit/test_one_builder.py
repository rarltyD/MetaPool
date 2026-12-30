"""One builder per database, whatever --work folder each was given."""
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

try:
    import fcntl
except ImportError:         # Windows: the builders run inside Linux
    fcntl = None

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(fcntl, "Linux's file locks")
class OneBuilderTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("build_nr_euk_n148", ROOT / "scripts" / "build_nr_euk.py")
        self.script = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, "path", list(sys.path)):
            spec.loader.exec_module(self.script)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.databases = Path(self.temporary.name) / "databases"

    def test_a_second_builder_of_the_same_database_is_refused(self):
        first = self.script.hold_destination(self.databases / "nr_euk")
        with self.assertRaisesRegex(SystemExit, "Another builder is already making .*nr_euk"):
            self.script.hold_destination(self.databases / "nr_euk")
        self.script.hold_destination(self.databases / "viruses").close()    # another database is nobody's business
        first.close()                                                       # as the end of its process does
        self.script.hold_destination(self.databases / "nr_euk").close()

    def test_the_small_file_is_not_a_database(self):
        self.script.hold_destination(self.databases / "nr_euk").close()
        self.assertEqual([path.name for path in self.databases.iterdir()], [".nr_euk.building.lock"])
        self.assertFalse((self.databases / "nr_euk").exists())


if __name__ == "__main__":
    unittest.main()
