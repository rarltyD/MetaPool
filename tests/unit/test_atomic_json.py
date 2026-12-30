import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from metapool.core import files
from metapool.runtime import store


class AtomicJsonTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "state.json"
        self.old = b'{"state": "old complete"}\n'
        self.path.write_bytes(self.old)
        self.new = {"state": "новое завершённое состояние", "completed_parts": 3}

    def error(self, winerror):
        error = PermissionError("controlled file replacement refusal")
        if winerror is not None:
            error.winerror = winerror
        return error

    def operation_os(self, name, replace):
        # Mock only the module's operation interface. Replacing real global
        # os.name would change pathlib's platform choice on native Linux.
        return SimpleNamespace(name=name, replace=replace, fdopen=os.fdopen, fsync=os.fsync)

    def assert_no_temporary(self):
        self.assertEqual(list(self.root.glob("state.json.*.tmp")), [])

    def test_temporary_windows_lock_preserves_old_json_until_atomic_replace(self):
        for code in (5, 32, 33):
            with self.subTest(winerror=code):
                self.path.write_bytes(self.old)
                calls, source_paths = 0, []
                original = os.replace

                def replace(source, target):
                    nonlocal calls
                    calls += 1
                    source_paths.append(source)
                    self.assertEqual(self.path.read_bytes(), self.old)
                    self.assertEqual(json.loads(Path(source).read_text(encoding="utf-8")), self.new)
                    if calls <= 2:
                        raise self.error(code)
                    return original(source, target)

                proxy = self.operation_os("nt", replace)
                with patch.object(store, "os", proxy), patch.object(files, "os", proxy), patch.object(files.time, "sleep") as sleep:
                    store.atomic_json(self.path, self.new)
                self.assertEqual(calls, 3)
                self.assertEqual(len(set(source_paths)), 1)
                self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.05, 0.1])
                self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), self.new)
                self.assert_no_temporary()

    def test_persistent_windows_refusal_propagates_and_preserves_old_and_cleans_temp(self):
        error = self.error(32)
        calls = 0

        def replace(source, target):
            nonlocal calls
            calls += 1
            self.assertEqual(self.path.read_bytes(), self.old)
            raise error

        with patch.object(store, "os", self.operation_os("nt", replace)), patch.object(files, "os", self.operation_os("nt", replace)), patch.object(files.time, "sleep") as sleep:
            with self.assertRaises(PermissionError) as raised:
                store.atomic_json(self.path, self.new)
        self.assertIs(raised.exception, error)
        self.assertEqual(calls, len(files.RETRY_DELAYS) + 1)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], list(files.RETRY_DELAYS))
        self.assertEqual(self.path.read_bytes(), self.old)
        self.assert_no_temporary()

    def test_linux_error_is_not_retried_even_if_it_has_a_winerror_attribute(self):
        error, calls = self.error(5), 0

        def replace(source, target):
            nonlocal calls
            calls += 1
            raise error

        with patch.object(store, "os", self.operation_os("posix", replace)), patch.object(files, "os", self.operation_os("posix", replace)), patch.object(files.time, "sleep") as sleep:
            with self.assertRaises(PermissionError) as raised:
                store.atomic_json(self.path, self.new)
        self.assertIs(raised.exception, error)
        self.assertEqual(calls, 1)
        sleep.assert_not_called()
        self.assertEqual(self.path.read_bytes(), self.old)
        self.assert_no_temporary()

    def test_other_windows_errors_fail_without_delay_and_preserve_original_json(self):
        for code in (None, 3, 112):
            with self.subTest(winerror=code):
                error = self.error(code)
                proxy = self.operation_os("nt", None)
                with patch.object(store, "os", proxy), patch.object(files, "os", proxy), patch.object(files.time, "sleep") as sleep:
                    with patch.object(proxy, "replace", side_effect=error) as replace:
                        with self.assertRaises(PermissionError) as raised:
                            store.atomic_json(self.path, self.new)
                self.assertIs(raised.exception, error)
                replace.assert_called_once()
                sleep.assert_not_called()
                self.assertEqual(self.path.read_bytes(), self.old)
                self.assert_no_temporary()


if __name__ == "__main__":
    unittest.main()
