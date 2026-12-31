"""Readiness must be based on explicit Linux execution, never a status banner."""

import json
import subprocess
import unittest
from unittest.mock import patch

import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)
from metapool.platform.wsl import decode_wsl_output, probe_wsl


class WslTests(unittest.TestCase):
    def probe(self, responses, **kwargs):
        def capture(argv, **options):
            self.assertIs(options["shell"], False)
            self.assertTrue(options["capture_output"])
            self.assertGreater(options["timeout"], 0)
            response = responses[len(calls)]
            calls.append(argv)
            if isinstance(response, BaseException):
                raise response
            exit_code, stdout, stderr = response
            return subprocess.CompletedProcess(argv, exit_code, stdout, stderr)
        calls = []
        with patch("metapool.platform.wsl.shutil.which", return_value="C:/Windows/System32/wsl.exe"), patch("metapool.platform.wsl._current_user", return_value="desktop-user"), patch("metapool.platform.wsl.subprocess.run", side_effect=capture):
            result = probe_wsl(**kwargs)
        return result, calls

    def prefix(self, distributions=""):
        return [(0, "Версия WSL: 3.0.1.0\r\nВерсия ядра: 6.6.87.2-1\r\n".encode("utf-16-le"), b""),
                (0, "Default version: 2\r\nWSL2 cannot start; virtualization is unavailable".encode("utf-16-le"), b""),
                (0, distributions.encode("utf-16-le"), b"")]

    def test_exit_zero_warning_and_empty_inventory_is_not_ready(self):
        result, calls = self.probe(self.prefix())
        self.assertEqual(result.state, "no_distro")
        self.assertTrue(result.installed)
        self.assertFalse(result.ready)
        self.assertEqual(len(calls), 3)
        self.assertNotIn("--exec", sum(calls, []))
        facts = json.loads(json.dumps(result.to_dict()))
        self.assertEqual(facts["versions"]["Версия WSL"], "3.0.1.0")
        self.assertEqual(facts["versions"]["Версия ядра"], "6.6.87.2-1")
        self.assertIn("virtualization", facts["commands"][1]["stdout"])
        self.assertEqual(facts["current_user"], "desktop-user")

    def test_registered_distro_without_explicit_selection_is_only_installed(self):
        result, calls = self.probe(self.prefix("Ubuntu\r\n"))
        self.assertEqual(result.state, "installed")
        self.assertFalse(result.ready)
        self.assertEqual(result.distributions, ("Ubuntu",))
        self.assertEqual(len(calls), 3)

    def test_unknown_selection_does_not_start_default_or_other_distro(self):
        result, calls = self.probe(self.prefix("Ubuntu\r\n"), selected_distribution="Debian")
        self.assertFalse(result.ready)
        self.assertEqual(result.selected_distribution, "Debian")
        self.assertEqual(len(calls), 3)
        self.assertIn("not registered", result.reason)

    def test_linux_failure_even_with_successful_status_is_unavailable(self):
        result, calls = self.probe(self.prefix("Ubuntu\r\n") + [(1, b"", b"HCS_E_HYPERV_NOT_INSTALLED")], selected_distribution="Ubuntu")
        self.assertEqual(result.state, "runtime_unavailable")
        self.assertFalse(result.ready)
        self.assertEqual(calls[-1], ["C:/Windows/System32/wsl.exe", "--distribution", "Ubuntu", "--exec", "/bin/true"])
        self.assertIn("HCS_E_HYPERV", result.commands[-1].stderr)

    def test_explicit_registered_name_is_one_safe_argument(self):
        name = "Lab Linux & echo no-shell"
        result, calls = self.probe(self.prefix(name + "\r\n") + [(0, b"", b"")], selected_distribution=name)
        self.assertTrue(result.ready)
        self.assertEqual(calls[-1][2], name)
        self.assertEqual(calls[-1][-2:], ["--exec", "/bin/true"])
        self.assertEqual(len(calls[-1]), 5)

    def test_inventory_failure_blocks_smoke_and_timeout_is_preserved(self):
        responses = self.prefix("Ubuntu\r\n")
        responses[-1] = subprocess.TimeoutExpired(["wsl.exe", "--list", "--quiet"], 2,
                                                  output="partial\r\n".encode("utf-16-le"))
        result, calls = self.probe(responses, selected_distribution="Ubuntu", timeout=2)
        self.assertEqual(result.state, "runtime_unavailable")
        self.assertEqual(result.distributions, ())
        self.assertTrue(result.commands[-1].timed_out)
        self.assertEqual(result.commands[-1].stdout, "partial\r\n")
        self.assertEqual(len(calls), 3)

    def test_missing_wsl_does_not_attempt_commands(self):
        with patch("metapool.platform.wsl.shutil.which", return_value=None), patch("metapool.platform.wsl.subprocess.run") as run:
            result = probe_wsl()
        self.assertEqual(result.state, "not_installed")
        self.assertFalse(result.installed)
        self.assertFalse(result.executable_present)
        run.assert_not_called()

    def test_inbox_shim_does_not_prove_wsl_package_is_installed(self):
        result, calls = self.probe([(50, b"", b"version failed"),
                                    (1, b"", b"runtime failed"),
                                    (1, b"", b"list failed")])
        self.assertTrue(result.executable_present)
        self.assertFalse(result.installed)
        self.assertFalse(result.ready)
        self.assertEqual(result.state, "runtime_unavailable")
        self.assertEqual(len(calls), 3)

    def test_output_decodes_utf16_bom_utf16le_and_utf8(self):
        text = "Ubuntu\r\nЛаборатория Linux\r\n"
        self.assertEqual(decode_wsl_output(text.encode("utf-16")), text)
        self.assertEqual(decode_wsl_output(text.encode("utf-16-le")), text)
        self.assertEqual(decode_wsl_output(text.encode("utf-8")), text)
        self.assertEqual(decode_wsl_output("Тест".encode("utf-16-le")), "Тест")
        self.assertEqual(decode_wsl_output(None), "")

    def test_invalid_timeout_and_multiline_name_rejected_before_execution(self):
        with patch("metapool.platform.wsl.subprocess.run") as run:
            for value in (0, -1, 61, float("inf"), float("nan"), True):
                with self.assertRaises(ValueError):
                    probe_wsl(timeout=value)
            for name in ("", "Ubuntu\nDebian", "Ubuntu\x00"):
                with self.assertRaises(ValueError):
                    probe_wsl(selected_distribution=name)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
