"""Windows, pages and changes that are seen whole: which page is in sight, where the keys go, what is left behind."""
import ctypes
import os
import time
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import patch

import no_boxes  # noqa: F401  (a message box nobody expects fails the test)
from metapool.gui import smooth, theme, widgets
from test_theme import tk_root

SURFACES = smooth.native() is not None


def opacity(widget) -> int:
    """How far a child window with a surface of its own is seen (Windows): 0 to 255."""
    shade, flags, color = ctypes.c_ubyte(), ctypes.c_ulong(), ctypes.c_ulong()
    done = ctypes.windll.user32.GetLayeredWindowAttributes(ctypes.c_void_p(widget.winfo_id()), ctypes.byref(color), ctypes.byref(shade),
                                                           ctypes.byref(flags))
    assert done, "no surface"
    return shade.value


def cloaked(window) -> int:
    value = ctypes.c_int()
    assert ctypes.windll.dwmapi.DwmGetWindowAttribute(ctypes.c_void_p(int(window.wm_frame(), 16)), 14, ctypes.byref(value), 4) == 0
    return value.value


class Window(unittest.TestCase):
    PLAIN = False

    def setUp(self):
        if self.PLAIN:
            patcher = patch.object(smooth, "_native", False)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.root = tk_root(self)
        theme.apply(self.root)
        self.root.geometry("500x300+40+40")

    def beat(self, seconds: float = 0.0) -> None:
        """The window as it runs, timers and all."""
        done = []
        self.root.after(int(seconds * 1000) + 1, lambda: done.append(1))
        while not done:
            self.root.update()
        self.root.update_idletasks()

    def sized(self, size: str) -> None:
        """The window has this size; X11 as in ``there``."""
        self.root.geometry(size)
        self.beat(0.25)
        until, wanted = time.monotonic() + (0 if SURFACES else 3), tuple(map(int, size.split("x")))
        while (self.root.winfo_width(), self.root.winfo_height()) != wanted and time.monotonic() < until:
            self.beat(0.1)

    def there(self, widget) -> None:
        """It is on the screen: under X11 the desktop puts a window there and moves it in a time of its own."""
        until, before = time.monotonic() + (0 if SURFACES else 3), None
        while time.monotonic() < until:
            place = widget.winfo_viewable(), widget.winfo_rootx(), widget.winfo_rooty()
            if place == before and place[0] and place[1] < 0x4000:
                return
            before = place
            self.beat(0.1)


class PagesTests(Window):
    def setUp(self):
        super().setUp()
        self.pages = smooth.Pages(self.root)
        self.pages.pack(fill="both", expand=True)
        self.page, self.entry = [], []
        for number in range(3):
            page = ttk.Frame(self.pages, style="Page.TFrame")
            entry = ttk.Entry(page)
            entry.pack()
            ttk.Button(page, text="x").pack()
            self.pages.add(page, text=f"page {number}")
            self.page.append(page)
            self.entry.append(entry)
        self.beat(0.25)

    def sized(self, size: str) -> None:
        """And the pages out of sight have followed, which a busy PC does late."""
        super().sized(size)
        until = time.monotonic() + 36
        while self.pages._waiting is not None and time.monotonic() < until:
            self.beat(0.05)

    def seen(self) -> list[int]:
        """The pages that the user sees."""
        if self.pages._layers is None:
            return [number for number, page in enumerate(self.page) if page.winfo_ismapped()]
        above = self.pages.winfo_children()
        order = self.root.tk.splitlist(self.root.tk.call("winfo", "children", str(self.pages)))      # the topmost is the last
        self.assertEqual(len(above), len(order))
        return [number for number, page in enumerate(self.page) if opacity(page) == 255]

    def test_one_page_is_in_sight_and_it_is_the_chosen_one(self):
        self.assertEqual((self.seen(), self.pages.shown(), self.pages.select()), ([0], self.page[0], str(self.page[0])))
        changed = []
        self.pages.bind("<<NotebookTabChanged>>", lambda _: changed.append(self.pages.index(self.pages.select())))
        for way, number in ((2, 2), (self.page[1], 1), (str(self.page[0]), 0)):         # by its number, itself, by its name
            self.pages.select(way)
            self.beat()
            self.assertEqual((self.seen(), self.pages.shown()), ([number], self.page[number]))
        self.assertEqual(changed, [2, 1, 0])
        self.pages.select(0)                        # it is there already
        self.beat()
        self.assertEqual(changed, [2, 1, 0])
        self.assertEqual([self.pages.tab(page, "text") for page in self.pages.tabs()], ["page 0", "page 1", "page 2"])

    def test_what_changes_with_the_page_changes_before_it_is_seen(self):
        """The menu and the bar below the pages are set by this event: the user sees one change."""
        seen = []
        self.pages.bind("<<NotebookTabChanged>>", lambda _: seen.append((self.seen(), self.pages.index(self.pages.select()))))
        self.pages.select(2)
        self.pages.select(1)
        self.beat()
        if self.pages._layers is None:
            self.assertEqual([number for _, number in seen], [2, 1])
        else:
            self.assertEqual(seen, [([0], 2), ([2], 1)])
        self.assertEqual(self.seen(), [1])

    def test_one_page_is_in_sight_when_that_event_chooses_yet_another(self):
        self.pages.bind("<<NotebookTabChanged>>", lambda _: self.pages.select(2))
        self.pages.select(1)
        self.beat()
        self.assertEqual((self.seen(), self.pages.shown()), ([2], self.page[2]))

    def test_the_pages_have_the_size_of_the_place_when_they_are_chosen(self):
        for size in ("500x300", "820x440", "430x260"):
            wanted = tuple(map(int, size.split("x")))
            self.sized(size)
            if self.pages._layers is not None:      # those out of sight have followed: nothing is laid out when one opens
                self.assertEqual({(page.winfo_width(), page.winfo_height()) for page in self.page}, {wanted})
            for number in range(3):
                self.pages.select(number)
                self.root.update_idletasks()
                self.assertEqual((self.page[number].winfo_width(), self.page[number].winfo_height()), wanted)

    def test_a_page_opened_at_once_after_the_window_grew_has_the_new_size(self):
        if SURFACES:
            self.root.geometry("700x400")
            self.root.update()                      # the pages out of sight have not followed yet
        else:
            self.sized("700x400")
        self.pages.select(1)
        self.root.update_idletasks()
        self.assertEqual((self.page[1].winfo_width(), self.page[1].winfo_height()), (700, 400))

    def test_a_window_takes_the_keyboard_without_forcing_where_it_need_not(self):
        """Tk's «focus -force» falls on X11 when the window that had the keyboard is closed by then: it is for the
        moment another program has the keyboard, and a window of this one asks for it plainly."""
        window = tk.Toplevel(self.root)
        window.withdraw()
        asked = []
        with patch.object(tk.Misc, "focus_force", lambda one: asked.append(("force", str(one)))), \
             patch.object(tk.Misc, "focus_set", lambda one: asked.append(("set", str(one)))):
            with patch.object(tk.Misc, "focus_displayof", lambda one: self.root):      # this program has the keyboard
                smooth.show(window)
            self.assertEqual(asked, [("set", str(window))])
            asked.clear()
            with patch.object(tk.Misc, "focus_displayof", lambda one: None):           # another program has it
                smooth.show(window)
            self.assertEqual(asked, [("set", str(window)), ("force", str(window))])
        window.destroy()

    def test_what_is_typed_does_not_go_to_a_page_out_of_sight(self):
        self.entry[0].focus_force()
        self.beat()
        self.assertEqual(self.root.focus_lastfor(), self.entry[0])
        self.pages.select(1)
        self.beat()
        self.assertNotIn(str(self.page[0]), str(self.root.focus_lastfor()))
        outside = ttk.Entry(self.root)              # a field beside the pages keeps the focus
        outside.pack()
        outside.focus_force()
        self.beat()
        self.pages.select(2)
        self.beat()
        self.assertEqual(self.root.focus_lastfor(), outside)

    def test_nor_when_the_page_changes_while_another_window_has_the_keys(self):
        """An analysis ends and its results open: what is typed when the user comes back is not for the page before."""
        self.entry[0].focus_force()
        self.beat()
        other = ttk.Entry(tk.Toplevel(self.root))
        other.pack()
        self.beat()
        other.focus_force()
        self.beat()
        self.assertEqual(self.root.focus_lastfor(), self.entry[0])
        self.pages.select(1)
        self.beat()
        self.assertNotIn(str(self.page[0]), str(self.root.focus_lastfor()))
        self.assertEqual(other.focus_lastfor(), other)

    def test_the_tab_key_stays_on_the_page_in_sight(self):
        for number in (0, 2, 1):
            self.pages.select(number)
            self.beat()
            widget, visited = self.entry[number], []
            for _ in range(12):
                widget = widget.tk_focusNext()
                visited.append(str(widget))
            self.assertIn(str(self.entry[number]), visited)
            self.assertEqual({name for name in visited if ".!pages." in name and not name.startswith(str(self.page[number]))}, set())

    def test_the_window_can_be_closed_while_the_pages_wait_to_follow(self):
        for width in range(600, 700, 10):           # on a busy PC they may have followed before ``update`` is back
            self.root.geometry(f"{width}x360")
            self.root.update()
            if self.pages._waiting is not None:
                break
        self.assertEqual(self.pages._waiting is not None, self.pages._layers is not None)
        errors = []
        self.root.report_callback_exception = lambda *error: errors.append(error)
        self.pages.destroy()
        self.beat(0.3)
        self.assertEqual(errors, [])


class PlainPagesTests(PagesTests):
    """On Linux, and where Windows refuses."""
    PLAIN = True


class RefusedTests(Window):
    @unittest.skipUnless(SURFACES, "only Windows has surfaces")
    def test_pages_are_shown_the_plain_way_when_windows_refuses_a_surface(self):
        with patch.object(smooth._Native, "layer", side_effect=[True, True, False]) as layer:
            pages = smooth.Pages(self.root)             # before the window is there, as the programs do it
            pages.pack(fill="both", expand=True)
            page = [ttk.Frame(pages) for _ in range(3)]
            for one in page:
                pages.add(one)
            self.beat()
            self.assertIsNone(pages._layers)
            self.assertEqual([one.winfo_manager() for one in page], ["grid", "", ""])
            for number in (1, 2, 0):
                pages.select(number)
                self.beat()
                self.assertEqual([one.winfo_ismapped() for one in page], [place == number for place in range(3)])
            self.assertLessEqual(layer.call_count, 3)       # and not asked again


class ShowTests(Window):
    def test_a_window_is_there_when_it_is_shown(self):
        self.root.withdraw()
        label = tk.Label(self.root, text="x")
        label.pack()
        smooth.show(self.root)
        if self.PLAIN:
            self.root.update()                      # drawn in sight, as Tk does it
        self.there(label)
        self.assertEqual((self.root.state(), bool(label.winfo_ismapped())), ("normal", True))
        if SURFACES:
            self.assertEqual(cloaked(self.root), 0)

    @unittest.skipUnless(SURFACES, "only Windows hides a window from the screen while it is painted")
    def test_an_error_while_a_window_is_painted_does_not_leave_it_out_of_sight(self):
        self.root.withdraw()
        with patch.object(smooth, "settle", side_effect=RuntimeError("x")), self.assertRaises(RuntimeError):
            smooth.show(self.root)
        self.assertEqual((self.root.state(), cloaked(self.root)), ("normal", 0))

    def test_a_dialog_opens_whole_over_the_middle_of_its_window(self):
        self.beat()
        self.there(self.root)
        dialog = smooth.dialog(self.root, "A title", grab=True)
        self.assertEqual(dialog.state(), "withdrawn")           # while the code that fills it runs
        ttk.Label(dialog, text="x" * 30).pack(padx=40, pady=30)
        self.beat(0.1)
        self.there(dialog)
        self.assertEqual((dialog.state(), dialog.title(), str(dialog.grab_current())), ("normal", "A title", str(dialog)))
        middle = dialog.winfo_rootx() + dialog.winfo_width() / 2 - self.root.winfo_rootx() - self.root.winfo_width() / 2
        self.assertLess(abs(middle), 20)
        dialog.destroy()
        self.beat()
        self.assertIsNone(self.root.grab_current())

    def test_a_dialog_that_cannot_hold_the_others_yet_asks_again(self):
        """X11 refuses it until the desktop has put the dialog on the screen."""
        self.beat()
        self.there(self.root)
        real, tries = tk.Toplevel.grab_set, []

        def refused_twice(window):
            tries.append(window)
            if len(tries) < 3:
                raise tk.TclError("grab failed: window not viewable")
            real(window)
        with patch.object(tk.Toplevel, "grab_set", refused_twice):
            dialog = smooth.dialog(self.root, "x", grab=True)
            until = time.monotonic() + 20                   # it asks ten times a second, and a busy machine draws the dialog late
            while len(tries) < 3 and time.monotonic() < until:
                self.beat(0.05)
        self.assertEqual((len(tries), str(self.root.grab_current())), (3, str(dialog)))
        with patch.object(tk.Toplevel, "grab_set", lambda window: tries.append(window) or real(second)):       # another one has taken its turn meanwhile
            dialog.destroy()
            second = tk.Toplevel(self.root)
            self.beat(0.1)
            smooth._grab(second, None)
            third = tk.Toplevel(self.root)
            smooth._grab(third, None)
        self.assertEqual((len(tries), str(self.root.grab_current())), (4, str(second)))

    def test_a_dialog_and_a_hint_stay_on_the_monitor_of_their_window(self):
        self.beat()
        self.there(self.root)
        with patch.object(smooth, "screen", return_value=(100, 60, 400, 460)) as screen:
            dialog = smooth.dialog(self.root, "x")
            ttk.Frame(dialog, width=280, height=90).pack()
            self.beat(0.1)
            self.there(dialog)
            self.assertLess(abs(dialog.winfo_rootx() - (400 - 280 - 8)), 20)            # else over the middle of its window: 150
            label = tk.Label(self.root, text="x")
            label.pack(anchor="e")
            self.beat()
            tip = widgets.Tip(label, "a hint " * 20)
            tip.show()
            self.beat()
            self.assertEqual(tip.window.winfo_x(), max(104, 400 - tip.window.winfo_reqwidth() - 8))
            tip.hide()
        self.assertEqual(screen.call_args.args[1], label.winfo_rootx() - theme.px(12))

    def test_the_free_part_of_the_screen_is_that_of_a_monitor(self):
        left, top, right, bottom = smooth.screen(self.root, 50, 50)
        self.assertTrue(left <= 50 < right and top <= 50 < bottom, (left, top, right, bottom))
        self.assertLessEqual((right - left, bottom - top), (self.root.winfo_vrootwidth(), self.root.winfo_vrootheight()))
        if smooth.native() is not None:
            self.assertEqual(smooth.native().work_area(-90000, 50), smooth.native().work_area(-80000, 50))     # the nearest one

    def test_a_hint_closed_while_it_was_drawn_is_no_error(self):
        """Drawing the hint lets Tk answer what waits, and an answer can close it: «?» clicked twice quickly, the
        pointer leaving the control, the page left. The hint is then not drawn, and the window stands."""
        errors = []
        self.root.report_callback_exception = lambda *error: errors.append(error)
        help_button = widgets.Help(self.root, "a hint")
        help_button.pack()
        self.beat()
        closes = []
        with patch.object(tk.Toplevel, "update_idletasks", lambda window: closes.append(help_button.tip.hide())):
            help_button.invoke()                                    # as a click on it does
        self.assertEqual((len(closes), help_button.tip.window, errors), (1, None, []))
        help_button.invoke()                                        # and it opens as before afterwards
        self.beat()
        self.assertTrue(help_button.tip.window.winfo_exists())
        help_button.tip.hide()

    def test_a_dialog_closed_before_it_was_seen_is_no_error(self):
        errors = []
        self.root.report_callback_exception = lambda *error: errors.append(error)
        smooth.dialog(self.root, "x").destroy()
        self.beat(0.1)
        self.assertEqual(errors, [])

    def test_the_window_asked_for_comes_to_the_front(self):
        self.root.withdraw()
        smooth.front(self.root)
        self.beat(0.4)                              # above all others for 0.3 s
        self.assertEqual((self.root.state(), int(self.root.attributes("-topmost"))), ("normal", 0))


class HeldTests(Window):
    def setUp(self):
        super().setUp()
        self.label = tk.Label(self.root, text="before")
        self.label.pack(fill="both", expand=True)
        self.beat(0.1)
        self.there = self.root.winfo_children()

    def test_what_changes_is_painted_when_the_picture_above_it_goes(self):
        with smooth.held(self.label):
            self.assertEqual(len(self.root.winfo_children()) - len(self.there), int(smooth.native() is not None))
            self.label.configure(text="after")
        self.assertEqual((self.root.winfo_children(), self.label.cget("text")), (self.there, "after"))

    def test_an_error_goes_on_and_the_picture_does_not_stay(self):
        with self.assertRaisesRegex(ValueError, "x"), smooth.held(self.label):
            raise ValueError("x")
        self.assertEqual((self.root.winfo_children(), smooth._held), (self.there, set()))

    def test_one_picture_when_a_change_is_part_of_another(self):
        with smooth.held(self.label):
            inside = len(self.root.winfo_children())
            with smooth.held(self.label):
                self.assertEqual(len(self.root.winfo_children()), inside)
            self.assertEqual(len(self.root.winfo_children()), inside)
        self.assertEqual(self.root.winfo_children(), self.there)

    def test_what_is_destroyed_meanwhile_is_no_error(self):
        with smooth.held(self.label):
            self.label.destroy()
        self.assertEqual(self.root.winfo_children(), [])

    def test_timers_wait_until_the_change_is_done(self):
        ran = []
        self.root.after(0, lambda: ran.append(1))
        with smooth.held(self.label):
            smooth.settle(self.label)
            self.assertEqual(ran, [])
        self.beat()
        self.assertEqual(ran, [1])

    def test_a_window_out_of_sight_needs_no_picture(self):
        self.root.withdraw()
        self.beat()
        with smooth.held(self.label):
            self.assertEqual(self.root.winfo_children(), self.there)


class DrawnTests(Window):
    def setUp(self):
        super().setUp()
        self.bar = ttk.Frame(self.root)
        self.bar.pack(fill="x")
        self.button = [ttk.Button(self.bar, text=text) for text in ("one", "two")]
        self.button[0].pack()
        self.beat(0.1)
        self.painted = []
        for widget in (self.bar, *self.button):
            widget.bind("<Expose>", lambda event: self.painted.append(event.widget))

    def swap(self) -> None:
        self.button[0].pack_forget()
        self.button[1].pack()

    def test_what_has_come_and_gone_is_painted_at_the_end(self):
        with smooth.drawn(self.bar, self.button[1]):
            self.swap()
            self.assertEqual(self.painted, [])
        self.assertEqual(self.button[1].winfo_ismapped(), int(smooth.native() is not None))       # in its place already
        if smooth.native() is not None:
            self.assertEqual(self.painted, [self.bar, self.button[1]])
        self.beat()
        self.assertEqual([one.winfo_ismapped() for one in self.button], [0, 1])

    def test_nothing_is_laid_out_early_in_a_window_out_of_sight(self):
        """The windows set their bar while they are being made."""
        self.root.withdraw()
        self.beat()
        self.painted.clear()
        with smooth.drawn(self.bar, self.button[1]):
            self.swap()
        self.assertEqual((self.painted, self.button[1].winfo_ismapped()), ([], 0))


class PlainDrawnTests(DrawnTests):
    PLAIN = True


class PlainHeldTests(HeldTests):
    PLAIN = True


class PlainShowTests(ShowTests):
    PLAIN = True
    test_an_error_while_a_window_is_painted_does_not_leave_it_out_of_sight = None


class AskedTests(unittest.TestCase):
    def test_the_plain_way_can_be_asked_for(self):
        with patch.object(smooth, "_native", None), patch.dict(os.environ, {smooth.PLAIN: "1"}):
            self.assertIsNone(smooth.native())


if __name__ == "__main__":
    unittest.main()
