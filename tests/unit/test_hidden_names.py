"""A function that calls a name of its module must not bind that name itself.

scripts/install_linux.py imported `held` from the other installer and had a variable `held` in the same function: a first
installation worked, every update ended in «'int' object is not callable». No unit test runs that function on Windows, and only
tests/packaging/check_linux_release.sh saw it.
"""
import ast
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
DEFINED = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def own_names(function):
    """The names a function binds as variables or takes as arguments; not those of the functions inside it."""
    names, stack = {argument.arg for argument in ast.walk(function.args) if isinstance(argument, ast.arg)}, list(function.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (*DEFINED, ast.Lambda)):
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        stack.extend(ast.iter_child_nodes(node))
    return names


def hidden_names(text):
    """(line, function, name) where a function calls a name the module defines or imports, and binds the same name itself."""
    tree = ast.parse(text)
    module = {node.name for node in tree.body if isinstance(node, DEFINED)}
    module |= {alias.asname or alias.name for node in tree.body if isinstance(node, ast.ImportFrom) for alias in node.names}
    for function in ast.walk(tree):
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            given = {node.name for node in function.body if isinstance(node, DEFINED)}      # a function of its own by that name
            if hidden := (own_names(function) - given) & module:
                called = {node.func.id for node in ast.walk(function) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
                yield from ((function.lineno, function.name, name) for name in sorted(hidden & called))


class HiddenNameTests(unittest.TestCase):
    def test_the_reader_finds_the_fault_of_the_installer(self):
        fault = ("from other import held\n\n\ndef install(home, found):\n    held = open(home)\n    print(held)\n"
                 "    return [entry for entry in found if held(entry)]\n")
        self.assertEqual(list(hidden_names(fault)), [(4, "install", "held")])
        self.assertEqual(list(hidden_names(fault.replace("held = open(home)\n    print(held)", "alone = open(home)\n    print(alone)"))), [])
        self.assertEqual(list(hidden_names("from a import b\n\n\ndef c(b):\n    return b()\n")), [(4, "c", "b")])
        self.assertEqual(list(hidden_names("from a import b\n\n\ndef c():\n    def d():\n        b = 1\n        return b\n    return b() + d()\n")), [])

    def test_no_function_of_the_code_hides_a_name_it_calls(self):
        found = [f"{path.relative_to(ROOT).as_posix()}:{line} {function}: {name}"
                 for folder in ("src", "scripts", "tests") for path in sorted((ROOT / folder).rglob("*.py"))
                 for line, function, name in hidden_names(path.read_text(encoding="utf-8"))]
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
