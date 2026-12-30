"""How the scripts start: their help in a Windows pipe, their sibling modules under launch-python.

1. On a Russian Windows a Python whose output is a pipe or a file writes it in the ANSI code page,
   cp1251 (`-I` ignores PYTHONIOENCODING). A character outside it in `--help`, an arrow (U+2192) for
   example, stops the script with UnicodeEncodeError before it prints anything. Cyrillic is in cp1251.
2. The runtime's `launch-python` sets PYTHONSAFEPATH=1 (as `-P`; `-I` does the same), so Python does not put
   the script's folder on sys.path: `launch-python scripts/build_mpmem.py` stopped with
   ModuleNotFoundError: build_linux_engines. A script that imports another script puts its folder there first.
"""
import ast
from pathlib import Path
import re
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
# tests/runtime and tests/packaging are not in the copy published on GitHub (scripts/make_public_tree.py).
FOLDERS = tuple(folder for folder in ("scripts", "tests/runtime", "tests/packaging") if (ROOT / folder).is_dir())


def help_texts(path: Path) -> list[tuple[int, str]]:
    """(line, text) of the module docstring when the script uses __doc__, and of every literal
    help=, description=, epilog= or usage= argument."""
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    texts = []
    if "__doc__" in source and ast.get_docstring(tree, clean=False):
        texts.append((1, ast.get_docstring(tree, clean=False)))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for keyword in node.keywords:
                value = keyword.value
                if (keyword.arg in ("help", "description", "epilog", "usage") and isinstance(value, ast.Constant)
                        and isinstance(value.value, str)):
                    texts.append((value.lineno, value.value))
    return texts


class ScriptHelpEncodingTests(unittest.TestCase):
    def test_every_help_text_fits_cp1251(self):
        scripts = sorted(path for folder in FOLDERS for path in (ROOT / folder).glob("*.py"))
        self.assertGreater(len(scripts), 25)  # the glob found them (50 here, 31 in the published copy)
        found = []
        for path in scripts:
            for line, text in help_texts(path):
                outside = sorted({f"U+{ord(char):04X}" for char in text
                                  if char not in "\n\t" and not char.encode("cp1251", "ignore")})
                if outside:
                    found.append(f"{path.relative_to(ROOT).as_posix()}:{line} {' '.join(outside)}")
        self.assertEqual(found, [])

    def test_the_scan_sees_a_bad_character(self):
        with tempfile.TemporaryDirectory() as folder:
            sample = Path(folder) / "sample.py"
            sample.write_text('"""a \u2192 b"""\nimport argparse\nargparse.ArgumentParser(description=__doc__)\n'
                              'argparse.ArgumentParser().add_argument("--x", help="1\u20132 \u2264 3")\n',
                              encoding="utf-8")
            texts = help_texts(sample)
            self.assertEqual([line for line, _ in texts], [1, 4])
            self.assertFalse("\u2192".encode("cp1251", "ignore"))
            self.assertTrue("\u2013".encode("cp1251", "ignore"))  # an en dash is in cp1251
            self.assertFalse("\u2264".encode("cp1251", "ignore"))


class SiblingImportTests(unittest.TestCase):
    def test_a_script_that_imports_a_script_puts_its_folder_on_the_path(self):
        scripts = ROOT / "scripts"
        siblings = {path.stem for path in scripts.glob("*.py")}
        checked, missing = 0, []
        for path in sorted(scripts.glob("*.py")):
            lines = path.read_text(encoding="utf-8").splitlines()
            for number, line in enumerate(lines):
                found = re.match(r"\s*(?:from|import) (\w+)", line)
                if found and found.group(1) in siblings:
                    before = "\n".join(lines[:number])
                    checked += 1
                    if not re.search(r'sys\.path\.insert\(0, str\((Path\(__file__\)\.resolve\(\)\.parent|ROOT / "scripts")\)\)',
                                     before):
                        missing.append(f"{path.name}:{number + 1}")
                    break
        self.assertGreater(checked, 10)
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
