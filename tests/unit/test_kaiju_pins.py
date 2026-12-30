"""The Kaiju version in one place (metapool.kaiju_pins).

The values are pinned here as they are, and src/ and scripts/ are scanned so that code does not
write them again: an update of Kaiju then edits one module (docs/kaiju_update.md)."""
import ast
from pathlib import Path
import re
import unittest

from metapool import kaiju_pins

ROOT = Path(__file__).resolve().parents[2]


def string_constants(path: Path):
    """(line, text) of the string constants of a file, without docstrings (comments are not in the tree)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                docstrings.add(id(first.value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            yield node.lineno, node.value


class KaijuPinsTests(unittest.TestCase):
    def test_the_pinned_values(self):
        self.assertEqual(kaiju_pins.VERSION, "1.10.3")
        self.assertEqual(kaiju_pins.COMMIT, "a36cd21d1c04d17a4f7e3744c17e8e8508e69e3b")
        self.assertEqual(kaiju_pins.SOURCE, "vendor/kaiju-1.10.3")
        self.assertEqual(kaiju_pins.INDEX_FORMAT, "kaiju-native-LP64-le-v1.10.3")
        self.assertEqual(kaiju_pins.MEM_BUILDER_PROFILE, "kaiju-1.10.3-protein-no-revsort-v1")
        self.assertEqual(kaiju_pins.UPSTREAM_BUILD, "1.10.3-upstream-linux-ubuntu24-v1")
        self.assertEqual(kaiju_pins.MEM_LENGTHS_BUILD, "1.10.3-mem-lengths-v4-linux-ubuntu24-v3")
        self.assertEqual(kaiju_pins.MEM_LENGTHS_V4_EARLIER_BUILDS,
                         ("1.10.3-mem-lengths-v4-linux-ubuntu24-v2", "1.10.3-mem-lengths-v4-linux-ubuntu24-v1"))
        self.assertEqual(kaiju_pins.MEM_LENGTHS_V3_BUILD, "1.10.3-mem-lengths-v3-linux-ubuntu24-v1")
        self.assertEqual(kaiju_pins.MEM_LENGTHS_V2_BUILD, "1.10.3-mem-lengths-v2-linux-ubuntu24-v1")
        self.assertEqual(kaiju_pins.MEM_LENGTHS_V1_BUILD, "1.10.3-mem-lengths-v1-linux-ubuntu24-v1")
        self.assertEqual((kaiju_pins.MEM_LENGTHS_PATCHSET, kaiju_pins.MEM_LENGTHS_V3_PATCHSET,
                          kaiju_pins.MEM_LENGTHS_V2_PATCHSET, kaiju_pins.MEM_LENGTHS_V1_PATCHSET),
                         tuple(f"global-search-mem-lengths-v{version}" for version in (4, 3, 2, 1)))
        self.assertEqual(kaiju_pins.GREEDY_FRONTIER_BUILD, "1.10.3-greedy-frontier-v7-linux-ubuntu24-v3")
        self.assertEqual(kaiju_pins.GREEDY_FRONTIER_V7_EARLIER_BUILDS,
                         ("1.10.3-greedy-frontier-v7-linux-ubuntu24-v2", "1.10.3-greedy-frontier-v7-linux-ubuntu24-v1"))
        self.assertEqual(kaiju_pins.GREEDY_FRONTIER_V6_BUILD, "1.10.3-greedy-frontier-v6-linux-ubuntu24-v1")
        self.assertEqual(kaiju_pins.GREEDY_FRONTIER_V5_BUILD, "1.10.3-greedy-frontier-v5-linux-ubuntu24-v1")
        self.assertEqual(kaiju_pins.GREEDY_FRONTIER_V4_BUILD, "1.10.3-greedy-frontier-v4-linux-ubuntu24-v1")
        self.assertEqual(kaiju_pins.GREEDY_FRONTIER_V3_BUILD, "1.10.3-greedy-frontier-v3-linux-ubuntu24-v1")
        self.assertEqual(kaiju_pins.REMOVED_GREEDY_BUILDS, ("1.10.3-greedy-frontier-v1-linux-ubuntu24-v1",
                                                            "1.10.3-greedy-frontier-v2-linux-ubuntu24-v1"))
        self.assertEqual(kaiju_pins.HELPERS_TOOLS, "1.10.3-helpers-linux-ubuntu24-v1")
        self.assertEqual(kaiju_pins.DBTOOLS_TOOLS, "1.10.3-dbtools-linux-ubuntu24-v1")

    def test_the_current_builds_carry_the_version_and_the_source_is_here(self):
        for build in (kaiju_pins.UPSTREAM_BUILD, kaiju_pins.MEM_LENGTHS_BUILD, *kaiju_pins.MEM_LENGTHS_V4_EARLIER_BUILDS,
                      *kaiju_pins.GREEDY_FRONTIER_V7_EARLIER_BUILDS, kaiju_pins.MEM_LENGTHS_V3_BUILD,
                      kaiju_pins.MEM_LENGTHS_V2_BUILD, kaiju_pins.MEM_LENGTHS_V1_BUILD,
                      kaiju_pins.GREEDY_FRONTIER_BUILD, kaiju_pins.GREEDY_FRONTIER_V6_BUILD,
                      kaiju_pins.GREEDY_FRONTIER_V5_BUILD, kaiju_pins.GREEDY_FRONTIER_V4_BUILD,
                      kaiju_pins.GREEDY_FRONTIER_V3_BUILD,
                      kaiju_pins.HELPERS_TOOLS, kaiju_pins.DBTOOLS_TOOLS):
            self.assertTrue(build.startswith(kaiju_pins.VERSION + "-"), build)
        self.assertTrue((ROOT / kaiju_pins.SOURCE / "src" / "version.hpp").is_file())
        version = (ROOT / kaiju_pins.SOURCE / "src" / "version.hpp").read_text(encoding="utf-8")
        self.assertIn(f'"{kaiju_pins.VERSION}"', version)

    def test_the_modules_that_name_builds_use_the_pins(self):
        from metapool.engines.kaiju import adapter
        from metapool.platform import wsl_client
        from metapool.results import mem_replay
        from metapool.runtime import wsl_worker
        self.assertEqual(adapter.GREEDY_FRONTIER_BUILDS, (kaiju_pins.GREEDY_FRONTIER_BUILD,
                                                          *kaiju_pins.GREEDY_FRONTIER_V7_EARLIER_BUILDS,
                                                          kaiju_pins.GREEDY_FRONTIER_V6_BUILD,
                                                          kaiju_pins.GREEDY_FRONTIER_V5_BUILD,
                                                          kaiju_pins.GREEDY_FRONTIER_V4_BUILD,
                                                          kaiju_pins.GREEDY_FRONTIER_V3_BUILD))
        self.assertEqual(adapter.MEM_V2_BUILDS, (kaiju_pins.MEM_LENGTHS_BUILD, *kaiju_pins.MEM_LENGTHS_V4_EARLIER_BUILDS,
                                                 kaiju_pins.MEM_LENGTHS_V3_BUILD,
                                                 kaiju_pins.MEM_LENGTHS_V2_BUILD, kaiju_pins.MEM_LENGTHS_V1_BUILD))
        from metapool.runtime import selection
        self.assertEqual((selection.MEM_LAST_CHECKPOINT_PATCHSET, selection.MEM_IN_PLACE_PATCHSET,
                          selection.MEM_SINGLE_PASS_PATCHSET, selection.MEM_V2_PATCHSET),
                         (adapter.MEM_LAST_CHECKPOINT_PATCHSET, adapter.MEM_IN_PLACE_PATCHSET,
                          adapter.MEM_SINGLE_PASS_PATCHSET, adapter.MEM_V2_PATCHSET))
        self.assertEqual(selection.MEM_PATCHSETS, adapter.MEM_V2_PATCHSETS)
        self.assertEqual(adapter.MEM_V2_PATCHSETS, (kaiju_pins.MEM_LENGTHS_PATCHSET,
                                                    kaiju_pins.MEM_LENGTHS_V3_PATCHSET,
                                                    kaiju_pins.MEM_LENGTHS_V2_PATCHSET,
                                                    kaiju_pins.MEM_LENGTHS_V1_PATCHSET))
        # the builds that read their index in place
        self.assertEqual(adapter.IN_PLACE_PATCHSETS, (kaiju_pins.MEM_LENGTHS_PATCHSET, kaiju_pins.MEM_LENGTHS_V3_PATCHSET,
                                                      "global-search-greedy-frontier-v7", "global-search-greedy-frontier-v6"))
        # every build the adapter takes has its patchset, protocol and ready line in the same order, the newest first
        self.assertEqual(adapter.LISTING_PATCHSETS, tuple(f"global-search-greedy-frontier-v{version}" for version in (7, 6, 5, 4, 3)))
        self.assertEqual(set(adapter.GREEDY_FRONTIER_PROTOCOLS), set(adapter.LISTING_PATCHSETS))
        self.assertEqual(set(adapter.SESSION_READY_LINES), set(adapter.LISTING_PATCHSETS))
        self.assertEqual(adapter.REMOVED_GREEDY_BUILDS, kaiju_pins.REMOVED_GREEDY_BUILDS)
        self.assertEqual(wsl_client.COMMIT, kaiju_pins.COMMIT)
        self.assertEqual(wsl_worker.COMMIT, kaiju_pins.COMMIT)
        self.assertEqual(mem_replay.BUILDER_PROFILE, kaiju_pins.MEM_BUILDER_PROFILE)

    def test_no_code_writes_the_kaiju_strings_again(self):
        forbidden = [re.escape(kaiju_pins.COMMIT), r"kaiju-native-LP64-le-v", r"vendor/kaiju-\d",
                     r"\b\d+\.\d+\.\d+-(upstream|mem-lengths|greedy-frontier|helpers|dbtools)-",
                     r"kaiju-\d+\.\d+\.\d+-protein", re.escape(kaiju_pins.VERSION)]
        pattern = re.compile("|".join(forbidden))
        files = sorted([*(ROOT / "src" / "metapool").rglob("*.py"), *(ROOT / "scripts").glob("*.py")])
        self.assertGreater(len(files), 100)
        found = []
        for path in files:
            if path.name == "kaiju_pins.py":
                continue
            for line, text in string_constants(path):
                if pattern.search(text):
                    found.append(f"{path.relative_to(ROOT).as_posix()}:{line}: {text[:80]!r}")
        self.assertEqual(found, [], "use metapool.kaiju_pins instead:\n" + "\n".join(found))


if __name__ == "__main__":
    unittest.main()
