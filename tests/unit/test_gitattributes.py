"""Pinned test data keeps its bytes on every checkout.

`tests/fixtures/*/manifest.json` pins the SHA-256 of each file beside it. A copy of the commit made with `core.autocrlf=true`
(a clone on Windows) gave those files Windows line ends, and `test_greedy_runtime_harness` failed on the pins. The internal
repository says `-text` for the folder; the public copy's own `.gitattributes` says it for every file.
"""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]


def rules(text: str) -> dict:
    """pattern -> attributes of each rule line (a later line of one pattern adds to the earlier)."""
    found: dict = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            pattern, *attributes = line.split()
            found.setdefault(pattern, []).extend(attributes)
    return found


class AttributesTests(unittest.TestCase):
    def test_the_pinned_test_data_is_never_converted(self):
        found = rules((ROOT / ".gitattributes").read_text(encoding="utf-8"))
        self.assertTrue("-text" in found.get("tests/fixtures/**", []) or "-text" in found.get("*", []), found)

    def test_the_rules_are_read_as_git_reads_them(self):
        found = rules("# a comment\n*.cmd text eol=crlf\n\ntests/fixtures/** -text\n  *.sh   text   eol=lf  \n")
        self.assertEqual(found, {"*.cmd": ["text", "eol=crlf"], "tests/fixtures/**": ["-text"], "*.sh": ["text", "eol=lf"]})


if __name__ == "__main__":
    unittest.main()
