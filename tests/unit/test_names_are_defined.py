"""Every name the code uses is defined somewhere, every name it takes from a module of ours is there, and none is defined twice in one
place. Python says so only when the line runs, of the last not at all: a missing import in a command that is seldom used waits for a user."""
import ast
import builtins
from functools import lru_cache
from pathlib import Path
import symtable
import unittest

ROOT = Path(__file__).resolve().parents[2]
MADE_BY_PYTHON = {"__file__", "__name__", "__doc__", "__package__", "__path__", "__spec__", "__module__", "__qualname__", "__class__"}


def tables_of(source: str, name: str) -> list:
    def below(table):
        yield table
        for child in table.get_children():
            yield from below(child)
    return list(below(symtable.symtable(source, name, "exec")))


def of_the_module(tables: list) -> set[str]:
    return {symbol.get_name() for symbol in tables[0].get_symbols()
            if symbol.is_assigned() or symbol.is_imported() or symbol.is_namespace()} | {
            symbol.get_name() for table in tables for symbol in table.get_symbols()
            if symbol.is_declared_global() and symbol.is_assigned()} | MADE_BY_PYTHON


def undefined(source: str, name: str) -> list[str]:
    """«line of the function: name» of each name that is neither the module's, nor its function's, nor Python's own."""
    tables = tables_of(source, name)
    known = of_the_module(tables) | set(dir(builtins))
    return [f"{table.get_lineno()}: {symbol.get_name()}" for table in tables for symbol in table.get_symbols()
            if symbol.is_referenced() and (table is tables[0] or symbol.is_global()) and symbol.get_name() not in known]


@lru_cache(None)
def names_in(module: str) -> set[str]:
    """What can be imported from a module of `src`; nothing if there is no such module."""
    path = ROOT.joinpath("src", *module.split("."))
    file = next((one for one in (path.with_suffix(".py"), path / "__init__.py") if one.is_file()), None)
    if file is None:
        return set()
    inside = {one.stem for one in path.glob("*.py")} | {one.name for one in path.iterdir() if one.is_dir()} if path.is_dir() else set()
    return of_the_module(tables_of(file.read_text(encoding="utf-8-sig"), str(file))) | inside


def not_there(source: str) -> list[str]:
    """«line: module.name» of each name taken from a module of ours that has none."""
    return [f"{node.lineno}: {node.module}.{taken.name}" for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.ImportFrom) and not node.level and (node.module or "").split(".")[0] == "metapool"
            for taken in node.names if taken.name not in names_in(node.module)]


def twice(source: str) -> list[str]:
    """«line: name» of each class, function or method that takes the place of one with the same name: the first is never used, and
    the tests of a class that is defined twice are never run."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.Module, ast.ClassDef)):
            seen = set()
            for one in node.body:
                if isinstance(one, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    if one.name in seen and not one.decorator_list:     # a property and its setter have one name
                        found.append(f"{one.lineno}: {one.name}")
                    seen.add(one.name)
    return found


class NamesTests(unittest.TestCase):
    def test_what_is_looked_for(self):
        self.assertEqual(undefined("import os\ndef f(a):\n    return os.sep + a + b\n", "x"), ["2: b"])
        self.assertEqual(undefined("def f():\n    global a\n    a = 1\ndef g():\n    return a, len, [c for c in __file__]\n", "x"), [])
        self.assertEqual(undefined("print(a)\n", "x"), ["0: a"])
        self.assertEqual(not_there("from metapool.results import ranks\nfrom metapool.results.ranks import SUMMARY_RANKS\n"), [])
        self.assertEqual(not_there("def f():\n    from metapool.results.ranks import RANK\n    from metapool.rank import X\n"),
                         ["2: metapool.results.ranks.RANK", "3: metapool.rank.X"])
        self.assertEqual(twice("class A:\n    def f(self): pass\n    def f(self): pass\nclass B: pass\nclass A: pass\n"), ["5: A", "3: f"])
        self.assertEqual(twice("class A:\n    @property\n    def f(self): pass\n    @f.setter\n    def f(self, x): pass\ndef f(): pass\n"), [])

    def test_every_name_is_there(self):
        files = [*ROOT.glob("*.pyw"), *(path for folder in ("src", "scripts", "tests", "patches", "native")
                                        for path in (ROOT / folder).rglob("*.py*") if path.suffix in (".py", ".pyw"))]
        self.assertGreater(len(files), 200)
        for path in files:
            with self.subTest(path.relative_to(ROOT).as_posix()):
                source = path.read_text(encoding="utf-8-sig")
                self.assertEqual((undefined(source, str(path)), not_there(source), twice(source)), ([], [], []))


if __name__ == "__main__":
    unittest.main()
