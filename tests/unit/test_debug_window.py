"""«Debug…»: the window lists what analyses leave on the Linux disk, asks before deleting, sends the
worker only what may go, and says what was freed (gui/debug_window.py; the worker side: test_cleanup)."""
from pathlib import Path
import tempfile
import threading
import time
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import no_boxes  # noqa: F401  (a message box nobody expects fails the test)
from metapool.gui import app as gui, debug_window, i18n
from metapool.platform import native
from metapool.runtime.jobs import JobController

GIB = 1024 ** 3
FAILED = "20261201-100000-aaaaaaaaaaaa"
DONE = "20261202-100000-dddddddddddd"
RUNNING = "20261209-100000-111111111111"
LEFTOVER = "20261203-100000-ffffffffffff"
SURVEY = {
    "items": [
        {"id": RUNNING, "kind": "running", "state": "running", "spec": {"mode": "greedy_replay", "profile": {"mode": "greedy"}},
         "samples": 1, "bytes": 3 * GIB, "error": None},
        {"id": LEFTOVER, "kind": "leftover", "state": None, "note": "no configuration", "bytes": GIB // 2},
        {"id": DONE, "kind": "finished", "state": "completed", "spec": {"mode": "mem_replay", "profile": {"mode": "mem"}},
         "samples": 4, "bytes": 20 * GIB, "results_bytes": 2 * GIB, "error": None},
        {"id": "20261202-090000-cccccccccccc", "kind": "released", "state": "completed", "spec": {}, "samples": 1,
         "bytes": 0, "results_bytes": 0, "error": None},
        {"id": FAILED, "kind": "unfinished", "state": "failed", "spec": {"mode": "mem_replay", "profile": {"mode": "mem"}},
         "samples": 2, "bytes": 7 * GIB, "error": "Kaiju failed: out of memory"},
    ],
    "runtimes": [{"number": 16, "bytes": 45 * GIB, "unfinished": 3, "finished": 9, "databases": ["nr_euk_2026"],
                  "in_use": False, "newer": False},
                 {"number": 18, "bytes": GIB, "unfinished": 0, "finished": 1, "databases": [], "in_use": False,
                  "newer": True}],
    "imports": {"bytes": 6 * GIB, "count": 3, "free_bytes": 2 * GIB, "folder": "/x/imports"},
    "trash_bytes": GIB, "caches_bytes": GIB, "runtime_number": 17, "others_running": 0, "more": 0,
    "disk": {"drive": "G:", "windows_free": 3 * GIB, "writable": 3 * GIB, "linux_free": 900 * GIB,
             "linux_used": 300 * GIB, "disk_file": "/mnt/g/MetaPool/wsl/ext4.vhdx", "disk_bytes": 380 * GIB,
             "compactable": 80 * GIB},
}


def setUpModule():
    """The words of a window on Windows, wherever the tests run (on Linux itself no drive is named: test_native_linux)."""
    windows = patch.object(native, "HERE", False)
    windows.start()
    unittest.addModuleCleanup(windows.stop)


class PureTests(unittest.TestCase):
    def setUp(self):
        i18n.set_language("en")

    def test_rows_offer_only_what_may_go(self):
        rows = {row["iid"]: row for row in debug_window.rows(SURVEY)}
        self.assertEqual(rows["job:" + FAILED]["action"], ("runs", FAILED))
        self.assertEqual(rows["job:" + FAILED]["detail"], "Kaiju failed: out of memory")
        self.assertEqual(rows["job:" + FAILED]["state"], "Failed")
        self.assertEqual(rows["job:" + LEFTOVER]["action"], ("runs", LEFTOVER))
        self.assertEqual(rows["job:" + DONE]["action"], ("finished", DONE))
        self.assertIn("2.0 GiB", rows["job:" + DONE]["detail"])
        self.assertIsNone(rows["job:" + RUNNING]["action"])
        self.assertNotIn("job:20261202-090000-cccccccccccc", rows)          # released, nothing left
        self.assertEqual(rows["runtime:16"]["action"], ("runtimes", 16))
        self.assertIsNone(rows["runtime:18"]["action"])                     # newer: deleted from there
        self.assertEqual((rows["imports"]["action"], rows["imports"]["bytes"]), (("imports",), 2 * GIB))
        self.assertEqual(rows["trash"]["action"], ("trash",))
        damaged = dict(SURVEY, imports={"bytes": 6 * GIB, "count": 3, "free_bytes": None})
        self.assertIsNone({row["iid"]: row for row in debug_window.rows(damaged)}["imports"]["action"])

    def test_a_job_with_finished_results_is_kept_whatever_its_state_says(self):
        # a certificate of complete results (or a release record) keeps the job folder
        kept = dict(SURVEY, items=[{"id": FAILED, "kind": "kept", "state": "cancelled", "note": "has results",
                                    "spec": {}, "samples": 1, "bytes": GIB, "error": None}])
        row = {row["iid"]: row for row in debug_window.rows(kept)}["job:" + FAILED]
        self.assertEqual((row["group"], row["action"], row["state"]),
                         ("kept", None, "Has finished results: not deleted here"))
        i18n.set_language("ru")
        try:
            self.assertEqual(debug_window.rows(kept)[0]["state"], "Есть готовые результаты: здесь не удаляется")
        finally:
            i18n.set_language("en")

    def test_the_question_and_the_answer(self):
        rows = [row for row in debug_window.rows(SURVEY) if row["action"] is not None]
        text = debug_window.confirmation(rows, "G:")
        for part in ("1 unfinished analyses (7.0 GiB)", "1 leftovers (0.5 GiB)", "working files of 1 finished",
                     "older versions V16 (45.0 GiB)", "copies of reads", "interrupted deletions",
                     "cannot be undone", "drive G:"):
            self.assertIn(part, text)
        answer = {"freed_bytes": 7 * GIB, "done": [{"item": FAILED, "freed_bytes": 7 * GIB}],
                  "failed": [{"item": "runtime-v16", "error": "A MetaPool window is connected to "
                                                             "metapool-wsl-runtime-v16; close it, then delete again"}],
                  "stopped": True}
        said = debug_window.outcome(answer)
        self.assertTrue(said.startswith("Freed 7.0 GiB."))
        self.assertIn("V16: A MetaPool window is connected", said)
        self.assertIn("Stopped", said)
        i18n.set_language("ru")
        try:
            self.assertIn("К metapool-wsl-runtime-v16 подключено окно MetaPool", debug_window.outcome(answer))
        finally:
            i18n.set_language("en")
        self.assertIn("drive G:, which has 3.0 GiB free", debug_window.headline(SURVEY))
        self.assertIn("about 80.0 GiB", debug_window.headline(SURVEY))
        self.assertIn("was not found", debug_window.headline(dict(SURVEY, disk={"linux_used": 1, "linux_free": 2})))
        self.assertEqual(debug_window.size_text(5 * 1024 ** 2), "5 MiB")


class WindowTests(unittest.TestCase):
    def setUp(self):
        i18n.set_language("en")
        self.temporary = tempfile.TemporaryDirectory()
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.temporary.cleanup()
            self.skipTest(f"Tk display unavailable: {error}")
        self.root.withdraw()
        self.app = gui.MetaPoolApp(self.root, self.temporary.name,
                                   controller=JobController(Path(self.temporary.name) / "jobs"), language="en")
        self.requests = []
        self.fake = SimpleNamespace(cached_runs=[], supports_database_build=True, supports_greedy_replay=True,
                                    config={"distribution": "MetaPool-Ubuntu-24.04",
                                            "linux_root": "/home/metapool/metapool-wsl-runtime-v17"},
                                    cleanup_survey=lambda: SURVEY, cleanup=self.cleanup, cancel=lambda: None)
        self.app.controller = self.app._wsl_controller = self.fake

    def tearDown(self):
        self.root.destroy()
        self.temporary.cleanup()

    def cleanup(self, **request):
        self.requests.append(request)
        return {"freed_bytes": 7 * GIB, "done": [{"item": FAILED, "freed_bytes": 7 * GIB}], "failed": [],
                "stopped": False, "disk": {}}

    def settle(self):
        """Lets the background request end and the window take its events (and what they start)."""
        for _ in range(50):
            worker = self.app._worker
            if worker is not None:
                worker.join(timeout=60)
            self.app._poll()
            self.root.update()
            time.sleep(0.02)
            if not self.app.busy and self.app.events.empty():
                window = getattr(self.app, "_debug", None)
                if window is None or (window.pending is None and window.after is None):
                    self.root.update()
                    if not self.app.busy:
                        return

    def test_the_window_lists_asks_and_deletes_what_was_chosen(self):
        self.app.open_debug()
        self.settle()
        window = self.app._debug
        self.assertIsNotNone(window)
        tree = window.tree
        self.assertEqual(tree.get_children(), ("group:unfinished", "group:finished", "group:leftover", "group:runtimes",
                                               "group:other", "group:kept"))
        self.assertEqual(tree.get_children("group:kept"), ("job:" + RUNNING, "runtime:18"))
        self.assertIn("drive G:", window.headline.get())
        # a running job and a newer version are never sent, even when their group is selected
        tree.selection_set(("group:unfinished", "group:finished", "group:kept"))
        window._selected()
        with patch.object(debug_window.messagebox, "askyesno", return_value=True) as asked:
            window.delete()
            self.settle()
        self.assertIn("cannot be undone", asked.call_args.args[1])
        self.assertEqual(self.requests, [{"runs": [FAILED], "finished": [DONE], "runtimes": [], "imports": False,
                                          "trash": False}])
        self.assertIn("Freed 7.0 GiB.", window.note.get())
        # declined: nothing is sent
        tree.selection_set(("group:runtimes",))
        with patch.object(debug_window.messagebox, "askyesno", return_value=False):
            window.delete()
        self.settle()
        self.assertEqual(len(self.requests), 1)
        window.close()
        self.assertIsNone(self.app._debug)

    def test_an_error_is_said_in_the_window_not_in_a_box(self):
        def refuse():
            raise RuntimeError("This Linux runtime cannot show what analyses leave on its disk; update MetaPool "
                               "to use «Debug…»")
        self.fake.cleanup_survey = refuse
        with patch.object(gui.messagebox, "showerror") as box:
            self.app.open_debug()
            self.settle()
        box.assert_not_called()
        self.assertIn("update MetaPool", self.app._debug.note.get())
        self.app._debug.close()

    def test_answers_go_only_to_the_window_that_asked(self):
        # a window closed while its survey runs; until that survey has ended no other window opens,
        # so its answer is never drawn in a newer one
        release = threading.Event()

        def slow():
            release.wait(120)
            return dict(SURVEY, disk=dict(SURVEY["disk"], drive="Q:"))

        self.fake.cleanup_survey = slow
        self.app.open_debug()
        first = self.app._debug
        self.assertEqual((first.pending, self.app._debug_owner), ("survey", first))
        first.close()
        self.assertIsNone(self.app._debug)
        with patch.object(gui.messagebox, "showinfo") as told:
            self.app.open_debug()
        self.assertIn("Wait until the current action ends", told.call_args.args[1])
        self.assertIsNone(self.app._debug)
        seen = []
        first.handle = lambda kind, payload: seen.append(kind)
        release.set()
        self.settle()
        self.assertEqual(seen, ["debug_survey"])                       # to the closed window, which shows nothing
        self.assertIsNone(self.app._debug_owner)
        self.fake.cleanup_survey = lambda: SURVEY
        self.app.open_debug()
        self.settle()
        second = self.app._debug
        self.assertIsNot(second, first)
        self.assertIn("drive G:", second.headline.get())
        self.assertNotIn("drive Q:", second.headline.get())
        # an error of its own request is said in that window, not in a box of the main window
        def refuse(**request):
            raise RuntimeError("Nothing was deleted: [Errno 13] Permission denied")
        self.fake.cleanup = refuse
        second.tree.selection_set(("group:unfinished",))
        second._selected()
        with patch.object(debug_window.messagebox, "askyesno", return_value=True),                 patch.object(gui.messagebox, "showerror") as box:
            second.delete()
            self.settle()
        box.assert_not_called()
        self.assertIn("Nothing was deleted", second.note.get())
        second.close()

    def test_only_with_linux_and_never_while_busy(self):
        self.app.controller = JobController(Path(self.temporary.name) / "jobs")
        with patch.object(gui.messagebox, "showinfo") as told:
            self.app.open_debug()
        self.assertIn("connect to Linux first", told.call_args.args[1])
        self.assertIsNone(getattr(self.app, "_debug", None))


if __name__ == "__main__":
    unittest.main()
