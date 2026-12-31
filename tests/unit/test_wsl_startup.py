"""Real child-pipe startup diagnostics; synthetic output never certifies Kaiju.

The subprocess tests exercise binary pipes, bounded draining and an ordered
BrokenPipe race. Child stdout is deliberately malformed and must never become a
successful worker response, even when followed by a valid JSON frame.
"""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)
from metapool.core.files import staging_directory
from metapool.platform.wsl import decode_wsl_output
from metapool.platform.wsl_client import (
    JsonLineTransport, MAX_MESSAGE_BYTES, RemoteWorkerError, WslClientError,
    WslJobController, WslStartupError, startup_error,
)


CHILD = r'''
import json, sys, time
mode = sys.argv[1]
if mode == "early":
    sys.stdout.buffer.write("Пользователь не найден.\r\n".encode("utf-16-le"))
    sys.stdout.buffer.flush()
    sys.stderr.buffer.write(b"getpwnam(metapool_missing) failed 0\n")
    sys.stderr.buffer.flush()
    raise SystemExit(3)
if mode == "eof3":  # a worker that fails only when it is closed
    sys.stdin.buffer.read()
    raise SystemExit(3)
request = json.loads(sys.stdin.buffer.readline())
if mode == "split":
    raw = "Пользователь не найден.\r\n".encode("utf-16-le")
    sys.stdout.buffer.write(raw[:-1])
    sys.stdout.buffer.flush()
    time.sleep(.05)
    sys.stdout.buffer.write(raw[-1:] + "Вторая строка.\r\n".encode("utf-16-le"))
    sys.stdout.buffer.flush()
    sys.stderr.buffer.write(b"getpwnam(metapool_missing) failed 0\n")
elif mode == "stderr":
    sys.stderr.buffer.write(b"getpwnam(metapool_missing) failed 0\n")
elif mode == "large":
    sys.stdout.buffer.write(b"x" * (MAX := 4 * 65536) + b"\n")
    sys.stdout.buffer.flush()
    sys.stderr.buffer.write(b"y" * MAX + b"\n")
elif mode == "later_json":
    sys.stdout.buffer.write(b"launch failed\n")
    sys.stdout.buffer.flush()
    time.sleep(.05)
    sys.stdout.buffer.write((json.dumps({"protocol": 1, "id": request["id"],
        "type": "response", "ok": True, "result": {"should_not_be_accepted": True}})
        + "\n").encode("utf-8"))
elif mode == "after_valid":
    sys.stdout.buffer.write((json.dumps({"protocol": 1, "id": request["id"],
        "type": "response", "ok": True, "result": {"hello": True}})
        + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()
    json.loads(sys.stdin.buffer.readline())
    sys.stdout.buffer.write("Пользователь не найден.\r\n".encode("utf-16-le"))
elif mode == "wrong_hello":
    sys.stdout.buffer.write((json.dumps({"protocol": 1, "id": request["id"],
        "type": "response", "ok": True, "result": {"wrong_runtime": True}})
        + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()
    sys.stdin.buffer.read()
    raise SystemExit(0)
elif mode == "remote_error":
    sys.stdout.buffer.write((json.dumps({"protocol": 1, "id": request["id"],
        "type": "response", "ok": False, "error": {"type": "WorkerError",
        "message": "Pinned Linux/Python execution environment changed"}})
        + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()
    sys.stdin.buffer.read()
    raise SystemExit(0)
else:
    raise RuntimeError(mode)
sys.stdout.buffer.flush()
sys.stderr.buffer.flush()
raise SystemExit(3)
'''


CONFIG = {"distribution": "explicit-test-distro", "user": "metapool_missing"}


class GatedReader:
    """Order the real closed-pipe write before observing the child's output."""
    def __init__(self, stream, released):
        self.stream, self.released = stream, released

    def readline(self, *args, **kwargs):
        if not self.released.wait(60):
            raise RuntimeError("The test did not release its binary reader")
        return self.stream.readline(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self.stream, name)


class StartupPipeTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path(__file__).resolve().parents[2] / "work/test-wsl-startup"
        self.root = staging_directory(self.parent, "case-")
        self.script = self.root / "binary-child.py"
        self.script.write_text(CHILD, encoding="utf-8")
        self.transports = []

    def tearDown(self):
        for transport in self.transports:
            try:
                transport.close(timeout=60)
            except WslClientError:
                pass
        resolved = self.root.resolve()
        if resolved.parent != self.parent.resolve() or not resolved.name.startswith("case-"):
            raise RuntimeError("Test cleanup escaped the workspace directory")
        shutil.rmtree(resolved)

    def start(self, mode, **kwargs):
        transport = JsonLineTransport([sys.executable, "-I", "-B", str(self.script), mode], **kwargs)
        self.transports.append(transport)
        return transport

    def failed(self, mode):
        transport = self.start(mode)
        with self.assertRaises(WslClientError) as caught:
            transport.request("hello", timeout=60)
        # The child exits with 3 by itself. A close before that exit reports the code; a close
        # after it does not repeat it (the request already failed, and the window must stay
        # closable). Which comes first depends on timing: under load the child may exit first.
        try:
            shutdown = transport.close(timeout=60)
        except WslClientError:
            pass
        else:
            self.assertEqual((shutdown["shutdown_method"], shutdown["exit_code"]), ("already exited", 3))
        return transport, caught.exception

    def controller(self, factory):
        root = "/home/metapool_missing/metapool-wsl-runtime-test"
        config = dict(CONFIG, schema_version=1, linux_root=root,
                      python=root + "/runtime/python/launch-python",
                      worker_module="metapool.runtime.wsl_worker", runtime_id="runtime-test",
                      runtime_fingerprint="1" * 64, worker_manifest_sha256="2" * 64,
                      identity={"username": CONFIG["user"], "uid": 1000,
                                "home": "/home/" + CONFIG["user"]})
        (self.root / "wsl-worker.json").write_text(json.dumps(config), encoding="utf-8")
        return WslJobController(self.root, transport_factory=factory)

    def test_split_utf16_is_drained_as_diagnostic_without_accepting_a_frame(self):
        transport, error = self.failed("split")
        self.assertFalse(transport.received_protocol_frame)
        text = decode_wsl_output(bytes(transport.stdout_tail))
        self.assertEqual(text, "Пользователь не найден.\r\nВторая строка.\r\n")
        diagnostic = startup_error(CONFIG, transport, error)
        self.assertEqual(diagnostic.user, CONFIG["user"])
        self.assertEqual(diagnostic.distribution, CONFIG["distribution"])
        self.assertIn("Пользователь не найден", diagnostic.diagnostic)
        self.assertIn("Вторая строка", diagnostic.diagnostic)
        self.assertEqual(diagnostic.code, "missing_user")
        self.assertIn("selected Linux user was not found", str(diagnostic))

    def test_stderr_only_eof_retains_the_account_error(self):
        transport, error = self.failed("stderr")
        self.assertFalse(transport.received_protocol_frame)
        self.assertEqual(bytes(transport.stdout_tail), b"")
        diagnostic = startup_error(CONFIG, transport, error)
        self.assertIn("getpwnam(metapool_missing)", diagnostic.diagnostic)
        self.assertEqual(diagnostic.code, "missing_user")

    def test_close_reports_a_failing_shutdown_but_not_an_earlier_death(self):
        # both outcomes of close() pinned (failed() above accepts either, by timing)
        running = self.start("eof3")
        with self.assertRaisesRegex(WslClientError, "shutdown returned 3"):
            running.close(timeout=60)
        dead = self.start("early")
        dead.process.wait(timeout=60)
        self.assertEqual(dead.close(timeout=60), {"worker_exit_confirmed": True, "exit_code": 3,
                                                 "shutdown_method": "already exited"})

    def test_rejected_startup_drains_large_streams_but_bounds_both_captures(self):
        transport, _ = self.failed("large")
        self.assertFalse(transport.received_protocol_frame)
        self.assertGreater(len(transport.stdout_tail), 0)
        self.assertGreater(len(transport.stderr_tail), 0)
        self.assertLessEqual(len(transport.stdout_tail), MAX_MESSAGE_BYTES)
        self.assertLessEqual(len(transport.stderr_tail), MAX_MESSAGE_BYTES)
        self.assertEqual(transport.process.returncode, 3)
        self.assertFalse(transport._reader.is_alive())
        self.assertFalse(transport._stderr.is_alive())

    def test_valid_json_after_rejected_startup_never_restores_the_channel(self):
        transport, _ = self.failed("later_json")
        self.assertFalse(transport.received_protocol_frame)
        self.assertTrue(transport._closed)
        self.assertEqual(transport._pending, {})
        with self.assertRaises(WslClientError):
            transport.request("hello", timeout=1)

    def test_binary_junk_after_a_valid_frame_is_still_a_protocol_failure(self):
        transport = self.start("after_valid")
        self.assertEqual(transport.request("hello", timeout=60), {"hello": True})
        self.assertTrue(transport.received_protocol_frame)
        with self.assertRaisesRegex(WslClientError, "invalid UTF-8 JSON"):
            transport.request("catalog", timeout=60)
        self.assertTrue(transport.received_protocol_frame)

    def test_broken_first_write_does_not_hide_later_captured_startup_output(self):
        released = threading.Event()

        def exited_process(argv, **kwargs):
            process = subprocess.Popen(argv, **kwargs)
            self.assertEqual(process.wait(timeout=60), 3)
            process.stdout = GatedReader(process.stdout, released)
            return process

        transport = self.start("early", process_factory=exited_process)
        try:
            with self.assertRaisesRegex(WslClientError, "Cannot send control request") as caught:
                transport.request("hello", timeout=60)
        finally:
            released.set()
        # It had exited before close(): reported to the request above, not raised again.
        self.assertEqual(transport.close(timeout=60)["shutdown_method"], "already exited")
        self.assertFalse(transport.received_protocol_frame)
        diagnostic = startup_error(CONFIG, transport, caught.exception)
        self.assertIn("Пользователь не найден", diagnostic.diagnostic)
        self.assertIn("getpwnam(metapool_missing)", diagnostic.diagnostic)
        self.assertEqual(diagnostic.code, "missing_user")

    def test_controller_reports_absent_wsl_without_attempting_a_fallback_process(self):
        calls = []
        client = self.controller(lambda *args, **kwargs: calls.append(args))
        with patch("metapool.platform.wsl_client.shutil.which", return_value=None), \
                self.assertRaises(WslStartupError) as caught:
            client.connect()
        self.assertEqual(caught.exception.code, "wsl_unavailable")
        self.assertEqual(calls, [])
        self.assertIsNone(client._transport)

    def test_controller_preserves_launch_permission_failure_and_exception_cause(self):
        original = PermissionError("launch refused")

        def denied(*args, **kwargs):
            raise original

        client = self.controller(denied)
        with patch.object(client, "_prefix", return_value=["explicit-wsl"]), \
                self.assertRaises(WslStartupError) as caught:
            client.connect()
        self.assertEqual(caught.exception.code, "access_denied")
        self.assertIs(caught.exception.__cause__, original)
        self.assertIsNone(client._transport)

    def test_controller_never_relabels_a_valid_frame_with_wrong_runtime_as_launch_failure(self):
        client = self.controller(lambda *args, **kwargs: self.start("wrong_hello"))
        with patch.object(client, "_prefix", return_value=["explicit-wsl"]), \
                self.assertRaisesRegex(WslClientError, "runtime identity differs") as caught:
            client.connect()
        self.assertNotIsInstance(caught.exception, WslStartupError)
        self.assertTrue(self.transports[-1].received_protocol_frame)

    def test_controller_preserves_remote_error_even_when_its_text_matches_a_startup_reason(self):
        client = self.controller(lambda *args, **kwargs: self.start("remote_error"))
        with patch.object(client, "_prefix", return_value=["explicit-wsl"]), \
                self.assertRaises(RemoteWorkerError) as caught:
            client.connect()
        self.assertNotIsInstance(caught.exception, WslStartupError)
        self.assertTrue(self.transports[-1].received_protocol_frame)


class StartupClassificationTests(unittest.TestCase):
    def diagnose(self, stderr=b"", stdout=b"", error=None):
        transport = SimpleNamespace(stdout_tail=stdout, stderr_tail=stderr)
        return startup_error(CONFIG, transport, error or WslClientError("launch did not confirm hello"))

    def test_another_missing_username_is_not_evidence_for_the_selected_account(self):
        diagnostic = self.diagnose(b"getpwnam(another_user) failed 0\n")
        self.assertEqual(diagnostic.code, "startup_failed")
        self.assertIn("another_user", diagnostic.diagnostic)
        self.assertEqual(diagnostic.user, "metapool_missing")

    def test_environment_mismatch_is_reported_without_weakening_the_pin(self):
        diagnostic = self.diagnose(b"Pinned Linux/Python execution environment changed\n")
        self.assertEqual(diagnostic.code, "environment_changed")
        self.assertIn("earlier jobs are kept", str(diagnostic))

    def test_machine_readable_wsl_codes_do_not_depend_on_the_windows_language(self):
        for raw, expected in ((b"WSL_E_DISTRO_NOT_FOUND", "missing_distribution"),
                              (b"WSL_E_USER_NOT_FOUND", "missing_user"),
                              (b"HCS_E_HYPERV_NOT_INSTALLED", "wsl_unavailable"),
                              (b"HCS_E_SERVICE_NOT_AVAILABLE", "wsl_unavailable"),
                              (b"WSL_E_WSL_OPTIONAL_COMPONENT_REQUIRED", "wsl_unavailable")):
            with self.subTest(raw=raw):
                self.assertEqual(self.diagnose(stdout=raw).code, expected)

    def test_permission_error_keeps_a_specific_launch_reason(self):
        self.assertEqual(self.diagnose(error=PermissionError("access refused")).code, "access_denied")

    def test_unknown_startup_reason_is_bounded_and_control_characters_are_removed(self):
        diagnostic = self.diagnose(error=WslClientError("x" * 20000 + "\x00\x1b\x07LAST\tLINE\n"))
        self.assertEqual(diagnostic.code, "startup_failed")
        self.assertLessEqual(len(diagnostic.diagnostic), 8192)
        self.assertNotIn("\0", diagnostic.diagnostic)
        self.assertNotIn("\x1b", diagnostic.diagnostic)
        self.assertNotIn("\x07", diagnostic.diagnostic)
        self.assertTrue(diagnostic.diagnostic.endswith("LAST\tLINE\n"))


if __name__ == "__main__":
    unittest.main()
