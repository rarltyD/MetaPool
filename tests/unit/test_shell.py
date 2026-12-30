"""The bar below the pages: which buttons it shows, and what of the window is covered while they change."""
import tempfile
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import patch

import no_boxes  # noqa: F401  (a message box nobody expects fails the test)
from metapool.gui import smooth, theme
from metapool.gui.shell import Shell
from test_theme import tk_root


class BarTests(unittest.TestCase):
    def setUp(self):
        self.root = tk_root(self)
        theme.apply(self.root)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root.geometry("900x560+40+40")
        self.shell = Shell(self.root, "MetaPool", tk.StringVar(self.root, "Ready."), project_root=folder.name, on_language=lambda: None,
                           on_section=lambda: self.shell.offer(*self.wanted()))
        self.shell.pack(fill="both", expand=True)
        self.page = [ttk.Frame(self.shell.pages, style="Page.TFrame") for _ in range(2)]
        self.button = [ttk.Button(self.shell.actions, text=text) for text in ("Check", "Start")]
        for page, name in zip(self.page, ("First", "Second")):
            self.shell.add(page, name, "new")
        self.shell.mark()
        self.root.update()

    def wanted(self) -> list[ttk.Button]:
        """The first page has both buttons, the second none."""
        return self.button if self.shell.pages.shown() is self.page[0] else []

    def there(self) -> list[int]:
        return [button.winfo_ismapped() for button in self.button]

    def test_the_bar_changes_with_the_page_and_nothing_is_covered_for_it(self):
        """A picture of the whole window above the change took 0.1 s and was seen as a change of its own."""
        self.assertEqual(self.there(), [1, 1])
        height = self.shell.bar.winfo_height()
        with patch.object(smooth, "held", side_effect=AssertionError("covered")):
            self.shell.pages.select(1)
            self.root.update()
            self.assertEqual((self.there(), self.shell.actions.winfo_ismapped()), ([0, 0], 0))
            self.shell.pages.select(0)
            self.root.update()
        self.assertEqual((self.there(), self.shell.bar.winfo_height()), ([1, 1], height))
        self.assertLess(self.button[0].winfo_x(), self.button[1].winfo_x())

    def test_the_window_is_covered_when_the_bar_becomes_higher(self):
        """The progress and its line make the page above them lower."""
        height = self.shell.bar.winfo_height()
        with patch.object(smooth, "held", wraps=smooth.held) as held:
            self.shell.offer(self.button[1], running=True)
            self.root.update()
            self.assertGreater(self.shell.bar.winfo_height(), height)
            self.assertEqual((self.there(), self.shell.progress.winfo_ismapped()), ([0, 1], 1))
            self.shell.offer(self.button[1], running=True)          # nothing new
            self.shell.offer(*self.button)
            self.root.update()
        self.assertEqual((held.call_count, self.there(), self.shell.progress.winfo_ismapped()), (2, [1, 1], 0))


if __name__ == "__main__":
    unittest.main()
