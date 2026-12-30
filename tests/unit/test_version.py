"""One version number. metapool.__version__ (window, run log, command line), pyproject.toml (START_HERE.txt,
portable-manifest.json) and what a visitor of the repository reads first must say the same."""
from datetime import datetime
from pathlib import Path
import re
import unittest

import metapool

ROOT = Path(__file__).resolve().parents[2]


class VersionTests(unittest.TestCase):
    def test_pyproject_and_the_package_have_one_version(self):
        text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertEqual(re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)[1], metapool.__version__)

    def test_what_a_visitor_reads_first_names_it(self):
        shown = metapool.display_version()
        read = {name: (ROOT / name).read_text(encoding="utf-8") for name in ("README.md", "CITATION.cff", "CHANGELOG.md")}
        self.assertEqual(re.search(r"^> \*\*Status:.*?version (\d[\w.-]*\w)", read["README.md"], re.MULTILINE)[1], shown)
        self.assertEqual(re.search(r'^version: "([^"]+)"', read["CITATION.cff"], re.MULTILINE)[1], shown)
        self.assertEqual(re.search(r"^## (\S+) — \d", read["CHANGELOG.md"], re.MULTILINE)[1], shown)    # its first section

    def test_the_day_of_the_release_is_one(self):
        cited = re.search(r'^date-released: "([^"]+)"', (ROOT / "CITATION.cff").read_text(encoding="utf-8"), re.MULTILINE)[1]
        said = re.search(r"^## \S+ — (.+)$", (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), re.MULTILINE)[1]
        month = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November",
                 "December"].index(said.split()[1]) + 1         # not %B, which is in the language of the computer
        self.assertEqual(datetime.strptime(cited, "%Y-%m-%d"), datetime(int(said.split()[2]), month, int(said.split()[0])))

    def test_the_shown_version(self):
        self.assertEqual(metapool.display_version("1.2.3.16"), "1.2.3p")
        self.assertEqual(metapool.display_version("1.3.0b1"), "1.3.0-beta")
        self.assertEqual(metapool.display_version("1.3.0b3"), "1.3.0-beta.3")
        self.assertEqual(metapool.display_version("1.3.0"), "1.3.0")
        self.assertEqual(metapool.display_version("1.0"), "1.0")


if __name__ == "__main__":
    unittest.main()
