"""mpmem and mpgreedy read 13-bit residues with one shared header (v4 builds)."""
from pathlib import Path
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
from metapool.results import residue_codec as codec  # noqa: E402
from metapool.results.greedy_levels import LEVELS_BUILDS  # noqa: E402
from metapool.results.packed_reference import PACKED_RESIDUE_BUILDS  # noqa: E402

HEADER = ROOT / "native/common/packed_residues.hpp"


class NativeResidueHeaderTests(unittest.TestCase):
    def test_both_tools_include_the_one_header_and_keep_no_copy(self):
        for name in ("native/mem_merge/mpmem.cpp", "native/greedy/mpgreedy.cpp"):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertEqual(text.count('#include "packed_residues.hpp"'), 1, name)
            self.assertNotIn("struct TripleTable", text, name)
            # included after the tool's fail(), which the header calls
            self.assertLess(text.index("static void fail("), text.index('#include "packed_residues.hpp"'), name)

    def test_header_states_the_codec_format(self):
        text = HEADER.read_text(encoding="utf-8")
        self.assertIn('"%s"' % codec.ALPHABET.decode(), text)
        self.assertIn("v / 400, v / 20 % 20, v % 20", text)
        self.assertIn("(13 * ((letters + 2) / 3) + 7) / 8 + %d" % codec.PADDING, text)
        self.assertEqual(re.findall(r'"\.(seq|r13)"', text), ["seq", "r13", "r13", "seq"])

    def test_v4_builds_pin_the_header_and_read_13_bit_residues(self):
        import build_mpmem
        for tool in ("mpmem", "mpgreedy"):
            self.assertEqual(build_mpmem.HEADERS[tool], [HEADER])
            self.assertIn(build_mpmem.TOOLS[tool][3], PACKED_RESIDUE_BUILDS)
        self.assertIn(build_mpmem.TOOLS["mpgreedy"][3], LEVELS_BUILDS)


if __name__ == "__main__":
    unittest.main()
