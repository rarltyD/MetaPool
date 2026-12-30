"""The code people's own Python reads is Python 3.10's, as pyproject.toml says.

MetaPool on Windows brings its Python; on a computer's own Linux the window runs with the system's (3.10 on Ubuntu 22.04,
3.11 on Debian 12), and one f-string of Python 3.12's kind kept the whole window from opening there. The tests run with
3.12, which reads such code without a word, so the code is read here for what the older ones refuse."""
import ast
import io
from pathlib import Path
import sys
import tokenize
import unittest

ROOT = Path(__file__).resolve().parents[2]
NEWER = {("hashlib", "file_digest"), ("datetime", "UTC"), ("enum", "StrEnum"), ("itertools", "batched"), ("typing", "Self"),
         ("typing", "override"), ("contextlib", "chdir"), ("os", "process_cpu_count"), ("os", "unshare"), ("os", "setns"),
         ("sys", "exception"), ("asyncio", "TaskGroup"), ("asyncio", "timeout"), ("math", "cbrt"), ("math", "exp2")}
NEWER_METHODS = {"is_junction", "isjunction", "add_note", "full_match", "from_uri", "splitroot", "blobopen"}
NEWER_ARGUMENTS = {"onexc", "walk_up", "case_sensitive", "process_group", "delete_on_close", "recurse_symlinks"}
NEWER_MODULES = {"tomllib", "annotationlib", "compression"}


def newer_strings(text):
    """f-strings only Python 3.12 can read (PEP 701): their own quote, a backslash, a comment or a line break in a field."""
    open_quotes = []
    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        kind = tokenize.tok_name[token.type]
        if kind == "FSTRING_START":
            quote = token.string.lstrip("rRbBfFuU")
            if any(quote[0] == other[0] and len(other) == 1 or quote == other for other in open_quotes):
                yield token.start[0], "an f-string in the field of one with the same quote"
            open_quotes.append(quote)
        elif kind == "FSTRING_END":
            open_quotes.pop()
        elif open_quotes and kind == "STRING":
            quote = token.string.lstrip("rRbBfFuU")
            if any(quote[0] == other[0] and len(other) == 1 or quote.startswith(other) for other in open_quotes):
                yield token.start[0], "the f-string's own quote in its field"
            if "\\" in token.string:
                yield token.start[0], "a backslash in the field of an f-string"
        elif open_quotes and kind == "COMMENT":
            yield token.start[0], "a comment in the field of an f-string"
        elif open_quotes and kind == "NL" and len(open_quotes[-1]) == 1:
            yield token.start[0], "a line break in the field of a one-line f-string"


def newer_names(text):
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in NEWER_MODULES:
                    yield node.lineno, f"module {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[0] in NEWER_MODULES:
                yield node.lineno, f"module {node.module}"
            for alias in node.names:
                if (node.module, alias.name) in NEWER:
                    yield node.lineno, f"{node.module}.{alias.name}"
        elif isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and (node.value.id, node.attr) in NEWER or node.attr in NEWER_METHODS:
                yield node.lineno, f".{node.attr}"
        elif isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg in NEWER_ARGUMENTS:
                    yield node.lineno, f"{keyword.arg}="
        elif type(node).__name__ in ("TryStar", "TypeAlias", "TypeVar", "TypeVarTuple", "ParamSpec"):
            yield getattr(node, "lineno", 0), type(node).__name__


@unittest.skipIf(sys.version_info < (3, 12), "only Python 3.12 splits an f-string into its parts; an older one refuses by itself")
class PythonVersionTests(unittest.TestCase):
    def test_the_reader_finds_what_only_a_newer_python_reads(self):
        for text in ("f'{d['a']}'\n", "f'{f'{x}'}'\n", "f'{chr(10).join(\"\\n\")}'\n", "f'{x # why\n}'\n",
                     "f'''{'''a'''}'''\n"):
            with self.subTest(text=text):
                self.assertTrue(list(newer_strings(text)))
        for text in ("f'{d[\"a\"]}'\n", "f\"{f'{x}'}\"\n", "f'{x}' 'y\\n'\n", "f'''{'a'}'''\n", "f'{x:>{width}}'\n",
                     "f'\\n{x}'\n", "f'''{\n x}'''\n"):
            with self.subTest(text=text):
                self.assertEqual(list(newer_strings(text)), [])

    def test_the_code_is_python_310(self):
        found = []
        for folder in ("src", "scripts"):
            for path in sorted((ROOT / folder).rglob("*.py")) + sorted((ROOT / folder).rglob("*.pyw")):
                text = path.read_text(encoding="utf-8")
                found += [f"{path.relative_to(ROOT).as_posix()}:{line}: {what}"
                          for reader in (newer_strings, newer_names) for line, what in reader(text)]
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
