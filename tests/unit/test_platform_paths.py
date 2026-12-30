"""Windows I/O spelling must not leak into the retained Cygwin adapter."""
import os
from pathlib import Path
import unittest

from metapool.core.winpaths import io_path, public_path
from metapool.platform.process import engine_path


class EnginePathTests(unittest.TestCase):
    def test_io_prefix_does_not_change_engine_path(self):
        selected = Path.cwd() / "reads with spaces.fna"
        platform = "windows-cygwin" if os.name == "nt" else "linux"
        actual = engine_path(io_path(selected), platform)
        self.assertEqual(actual, engine_path(selected, platform))
        if os.name == "nt":
            ordinary = public_path(io_path(selected))
            expected = "/cygdrive/" + ordinary.drive[0].lower() + ordinary.as_posix()[2:]
            self.assertEqual(actual, expected)
        else:
            self.assertEqual(actual, str(selected.resolve()))


if __name__ == "__main__":
    unittest.main()
