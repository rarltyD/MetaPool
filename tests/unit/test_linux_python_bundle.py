"""Local Python bundling guards, without changing system Python or packages."""
import importlib.util
import os
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("linux_python_bundle", ROOT / "scripts/bundle_linux_python.py")
bundle = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bundle)


class LinuxPythonBundleTests(unittest.TestCase):
    def test_unresolved_or_unrecognized_dependencies_fail(self):
        for value in ("libz.so.1 => not found\n", "unexpected loader output\n", "", "statically linked\n"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                bundle.parse_dependencies(value)
        self.assertEqual(bundle.parse_dependencies("statically linked\n", allow_static=True), {})

    def test_loader_names_and_absolute_dependency_paths_are_retained(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            library, loader = root / "libz.so.1", root / "ld-linux-x86-64.so.2"
            library.write_bytes(b"fixture")
            loader.write_bytes(b"fixture loader")
            # ldd emits POSIX paths even when the parser unit runs on Windows.
            fixtures = {"/fixtures/libz.so.1": library, "/fixtures/ld-linux-x86-64.so.2": loader}
            with patch.object(bundle, "Path", side_effect=lambda value: fixtures[value]):
                values = bundle.parse_dependencies("  libz.so.1 => /fixtures/libz.so.1 (0x00ab)\n"
                                                   "  /fixtures/ld-linux-x86-64.so.2 (0x00cd)\n")
            self.assertEqual(values, {"libz.so.1": library.resolve(), "ld-linux-x86-64.so.2": loader.resolve()})

    def test_stdlib_preserves_installed_modules_including_tests_and_ensurepip(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            keep = ("os.py", "encodings/__init__.py", "test/test_example.py", "ensurepip/__init__.py", "lib-dynload/_sqlite3.so")
            exclude = ("__pycache__/os.cpython-312.pyc", "package/__pycache__/cached.pyc",
                       "site-packages/unrelated.py", "dist-packages/unrelated.py", "old.pyo")
            for relative in keep + exclude:
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"fixture")
            self.assertEqual(set(bundle.stdlib_files(root)), set(keep))

    def test_incomplete_stdlib_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "os.py").write_bytes(b"fixture")
            with self.assertRaisesRegex(ValueError, "complete"):
                bundle.stdlib_files(root)

    def test_existing_bundle_refuses_before_scanning_or_replacing(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "old").write_bytes(b"original pinned copy")
            with patch.object(bundle, "plan_python") as plan:
                with self.assertRaises(FileExistsError):
                    bundle.bundle_python(root)
                plan.assert_not_called()
            self.assertEqual((root / "old").read_bytes(), b"original pinned copy")

    def test_environment_clears_loader_python_injection_and_keeps_wsl_identity(self):
        with patch.dict(os.environ, {"LD_PRELOAD": "bad.so", "LD_LIBRARY_PATH": "/bad", "LD_AUDIT": "audit.so",
                                     "LD_UNRECOGNIZED_FUTURE_FLAG": "flag", "GLIBC_TUNABLES": "bad",
                                     "PYTHONHOME": "/wrong", "PYTHONPATH": "/wrong-modules",
                                     "WSL_DISTRO_NAME": "MetaPool-Test"}, clear=True):
            env = bundle.clean_environment()
        self.assertFalse(any(name.startswith(("LD_", "PYTHON")) for name in env))
        self.assertNotIn("GLIBC_TUNABLES", env)
        self.assertEqual(env["WSL_DISTRO_NAME"], "MetaPool-Test")

    def test_dpkg_diversion_records_preserve_package_provenance(self):
        result = SimpleNamespace(returncode=1, stdout="diversion by libreadline8t64 from: /lib/example.so\n"
                                 "diversion by libreadline8t64 to: /lib/example.so.old\n"
                                 "libreadline8t64:amd64: /usr/lib/example.so\n", stderr="alternative not registered")
        with patch.object(subprocess, "run", return_value=result):
            owners = bundle.package_owners([Path("/usr/lib/example.so")])
        self.assertEqual(owners, {"libreadline8t64", "libreadline8t64:amd64"})

    @unittest.skipUnless(sys.platform == "linux" and Path("/usr/bin/dpkg-query").exists(), "Ubuntu's own Python is copied")
    def test_libraries_asked_for_while_a_program_runs_come_too(self):
        """glibc opens libgcc_s.so.1 itself, cutadapt's modules name libpthread.so.0: neither is in ldd's list of Python."""
        found = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c",
                                f"import json, runpy; plan = runpy.run_path({str(ROOT / 'scripts/bundle_linux_python.py')!r})['plan_python'](); "
                                "print(json.dumps({name: str(path) for name, path in plan['sources'].items()}))"],
                               capture_output=True, text=True, check=True, env=bundle.clean_environment()).stdout
        sources = json.loads(found)
        for name in bundle.ASKED_LATER:
            self.assertTrue(Path(sources["libraries/" + name]).is_file(), name)
        # … and what says at the installation that they come from the new folder opens each of them
        said = json.loads(subprocess.run([sys.executable, "-c", bundle.SMOKE_CODE, *bundle.ASKED_LATER], capture_output=True, text=True,
                                         check=True).stdout)
        self.assertEqual(set(bundle.ASKED_LATER) - {Path(path).name for path in said["shared_libraries"]}, set())

    def test_native_linux_is_required(self):
        with patch.object(bundle.sys, "platform", "win32"):
            with self.assertRaisesRegex(RuntimeError, "native Linux"):
                bundle.plan_python()


if __name__ == "__main__":
    unittest.main()
