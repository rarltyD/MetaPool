"""The look of the windows — colours that can be read, a change of the look in an open window, rows that wrap."""
import json
from pathlib import Path
import tempfile
import time
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import MagicMock, patch

import no_boxes  # noqa: F401  (a message box nobody expects fails the test)
from metapool.gui import drawing, i18n, start, theme, widgets
from metapool.gui.app import MetaPoolApp
from metapool.runtime.jobs import JobController

# (text, ground): every pair the windows show words in
WORDS = [("text", ground) for ground in ("page", "side", "head", "card", "field", "stripe", "select", "button", "button_hover",
                                         "nav", "nav_hover", "more", "more_pale", "less", "less_pale")]
WORDS += [("muted", ground) for ground in ("page", "side", "head", "card", "stripe", "nav_hover", "off")]
WORDS += [("on_accent", "accent"), ("on_accent", "hover"), ("soft_text", "card"), ("soft_text", "select"), ("warn_text", "card"),
          ("error", "side"), ("brand", "side"), ("blue", "side"), ("cleaner", "side"), ("genus", "side"), ("tip_text", "tip")]


def tk_root(test):
    try:
        root = tk.Tk()
    except tk.TclError as error:
        test.skipTest(f"Tk display unavailable: {error}")
    test.addCleanup(theme.select, theme.DEFAULT)
    test.addCleanup(root.destroy)
    return root


def sized(root, wide: int, high: int) -> None:
    """The window has this size, also on a screen that is smaller (GitHub's machines have 1024x768). The desktop of Linux gives it in a time of its own, and on a
    busy computer Tk does not wait for it."""
    root.maxsize(max(wide, root.winfo_screenwidth()), max(high, root.winfo_screenheight()))
    root.geometry(f"{wide}x{high}")
    root.update()
    until = time.monotonic() + 120
    while (root.winfo_width(), root.winfo_height()) != (wide, high) and time.monotonic() < until:
        time.sleep(0.02)
        root.update()


class PaletteTests(unittest.TestCase):
    def test_words_can_be_read_in_both_looks(self):
        self.assertEqual(set(theme.LIGHT), set(theme.DARK))
        for name, look in theme.THEMES.items():
            weak = [(text, ground, round(drawing.contrast(look[text], look[ground]), 2)) for text, ground in WORDS
                    if drawing.contrast(look[text], look[ground]) < 4.5]
            self.assertEqual(weak, [], name)
            # a picture or an edge that means something: 3
            for part, ground in (("bar", "card"), ("bar", "stripe"), ("ok", "side"), ("ok", "nav"), ("warn_text", "side"), ("accent", "card"), ("soft_text", "nav"),
                                 ("muted", "side"), ("muted", "field")):
                self.assertGreaterEqual(drawing.contrast(look[part], look[ground]), 3, (name, part, ground))

    def test_an_unknown_look_is_the_light_one(self):
        self.addCleanup(theme.select, theme.DEFAULT)
        self.assertEqual(theme.select("dark"), "dark")
        self.assertEqual(theme.PALETTE["page"], theme.DARK["page"])
        self.assertEqual(theme.select("no such look"), "light")
        self.assertEqual(theme.PALETTE, theme.LIGHT)

    def test_the_look_is_kept_beside_the_language(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(theme.saved(folder), "light")
            i18n.save_preference(folder, "de")
            i18n.save_setting(folder, theme.SETTING, "dark")
            self.assertEqual((theme.saved(folder), i18n.load_preference(folder)), ("dark", "de"))
            i18n.save_preference(folder, "ru")
            self.assertEqual((theme.saved(folder), i18n.load_preference(folder)), ("dark", "ru"))
            i18n.settings_path(folder).write_text('{"language": [], "%s": {}}' % theme.SETTING, encoding="utf-8")
            self.assertEqual((theme.saved(folder), i18n.load_preference(folder)), ("light", "en"))
            path = next(Path(folder).rglob("gui-settings.json"))
            settings = json.loads(path.read_text(encoding="utf-8"))
            path.write_text(json.dumps({**settings, theme.SETTING: 5}), encoding="utf-8")
            self.assertEqual(theme.saved(folder), "light")


class LookTests(unittest.TestCase):
    def test_an_open_window_changes_its_look(self):
        root = tk_root(self)
        theme.select("light")
        theme.apply(root)
        label = theme.paint(tk.Label(root, text="x"), background="side", foreground="cleaner")
        tree = ttk.Treeview(root, columns=("a",))
        for _ in range(2):
            tree.insert("", "end")
        theme.stripe(tree)
        icon = theme.icon(root, "jobs")
        gone = theme.paint(tk.Label(root), background="card")
        gone.destroy()
        root.update()
        before = icon.cget("data")
        theme.use(root, "dark")
        self.assertEqual((str(label.cget("background")), str(label.cget("foreground"))),
                         (theme.DARK["side"], theme.DARK["cleaner"]))
        self.assertEqual(str(tree.tag_configure("odd", "background")), theme.DARK["stripe"])
        self.assertEqual(str(ttk.Style(root).lookup("TLabel", "background")), theme.DARK["card"])
        self.assertEqual(str(root.cget("background")), theme.DARK["page"])
        self.assertNotEqual(icon.cget("data"), before)
        self.assertIs(theme.icon(root, "jobs"), icon)       # redrawn in place: the widgets that show it need nothing
        theme.use(root, "light")
        self.assertEqual(icon.cget("data"), before)

    def test_a_table_shows_a_whole_taxid_on_a_fine_screen(self):
        """Letters grow with the screen (Linux; Windows enlarges the window itself), so do the columns; and both with
        the size of the windows."""
        from tkinter import font as tkfont
        for dots, finer, roomy in ((dots, finer, roomy) for dots, finer in ((96, 1), (144, 1.5), (192, 2), (72, 1)) for roomy in (False, True)):
            scale = finer * (theme.SIZE if roomy else 1)
            with self.subTest(dots_to_the_inch=dots, scale=scale), patch.object(theme, "ROOMY", 0 if roomy else 10 ** 6):
                try:
                    root = tk.Tk()
                except tk.TclError as error:
                    self.skipTest(f"Tk display unavailable: {error}")
                try:
                    root.withdraw()
                    root.tk.call("tk", "scaling", dots / 72)
                    style = theme.apply(root)
                    _, tree = widgets.table(root, (("taxid", "Taxid", 80, "e", False),
                                                   ("name", "Name", 230, "w", True)), height=3)
                    width, row = tree.column("taxid", "width"), int(style.lookup("Treeview", "rowheight"))
                    self.assertAlmostEqual(row, 26 * scale, delta=1)
                    face = tkfont.Font(root=root, font=style.lookup("Treeview", "font"))
                    points = face.cget("size")       # what Tk took: whole points, or below zero dots
                    if len(theme._look(root).families) > 1:       # else a Tk without Xft, whose only font has one size
                        self.assertAlmostEqual(points * dots / 72 if points > 0 else -points, 13.3 * scale, delta=1.5)
                    self.assertLessEqual(face.measure("3047792"), width - theme.cell())
                    self.assertLessEqual(face.metrics("linespace"), row)
                    # a date in the list of analyses; the columns of dates are 110 dots or more
                    _, tree = widgets.table(root, (("started", "Started", 110, "w", False), ("mode", "Mode", 190, "w", True)), height=3)
                    self.assertLessEqual(face.measure("2026-12-28 20:08"), tree.column("started", "width") - theme.cell())
                finally:
                    root.destroy()

    def test_the_windows_are_drawn_larger_where_the_screen_has_room(self):
        """Not where a page would no longer fit, nor where Windows enlarges the whole window already (fewer lines then)."""
        for wide, lines, dots, larger, scale in ((1920, 1080, 96, True, 1), (1536, 864, 96, False, 1), (1366, 768, 96, False, 1),
                                                 (2560, 1440, 96, True, 1), (3840, 2160, 144, True, 1.5), (1920, 1080, 144, False, 1.5),
                                                 (1024, 768, 72, False, 1), (1280, 720, 96, False, 1)):
            with self.subTest(screen=(wide, lines), dots_to_the_inch=dots), patch.object(theme, "ROOMY", 1000):
                scale *= theme.SIZE if larger else 1
                root = MagicMock(**{"winfo_fpixels.return_value": dots, "winfo_screenheight.return_value": lines,
                                    "winfo_screenwidth.return_value": wide})
                self.assertAlmostEqual(theme._measure(root), scale)
                with patch.object(theme, "_scale", theme._measure(root)):
                    self.assertEqual(theme.px(10, 0, 1000), (int(10 * scale + 0.5), 0, int(1000 * scale + 0.5)))
                    self.assertEqual((theme.px(20), theme.letters(10)), (int(20 * scale + 0.5), -int(13.333 * scale + 0.5)))
                    start.opening_size(root)
                    width, height = map(int, root.geometry.call_args.args[0].split("x"))
                    least = root.minsize.call_args.args
                    self.assertTrue(least[0] <= width <= wide - 80 and least[1] <= height <= lines - 110, (least, width, height))
                    self.assertGreaterEqual(least[0], min(theme.px(960), wide - 80))
                    self.assertGreaterEqual(least[1], min(theme.px(640), lines - 110))

    def test_a_row_goes_on_in_the_next_line(self):
        root = tk_root(self)
        theme.apply(root)
        root.geometry("600x200")
        row = widgets.Flow(root)
        row.pack(fill="x")
        buttons = [row.add(ttk.Button(row, text="A long label of a button")) for _ in range(4)]
        for width, lines in ((theme.px(1200), 1), (theme.px(420), 2), (theme.px(190), 4)):
            sized(root, width, 300)
            for _ in range(5):
                root.update()
            self.assertEqual(len({button.winfo_y() for button in buttons}), lines, width)
            self.assertTrue(all(button.winfo_x() + button.winfo_width() <= width for button in buttons), width)
        row.show(buttons[1], False)
        root.update()
        self.assertFalse(buttons[1].winfo_ismapped())
        self.assertEqual(len({button.winfo_y() for button in buttons if button is not buttons[1]}), 3)
        row.show(buttons[1], True)
        root.update()
        self.assertTrue(buttons[1].winfo_ismapped())


    def test_both_scroll_bars_are_dragged_with_the_mouse(self):
        """The thumb of the one across had a name that Tk does not know for a thumb: only the wheel moved a wide table."""
        root = tk_root(self)
        theme.apply(root)
        sized(root, 400, 400)
        for way, size, there in (("horizontal", {"width": 200}, (40, 4)), ("vertical", {"height": 200}, (4, 40))):
            with self.subTest(way):
                moved = []
                bar = ttk.Scrollbar(root, orient=way, command=lambda *what: moved.append(what))
                bar.place(x=0, y=0, **size)
                bar.set(0.0, 0.5)
                root.update()
                bar.tk.call("ttk::scrollbar::Press", bar, *there)
                bar.tk.call("ttk::scrollbar::Drag", bar, *(place + 50 if place == 40 else place for place in there))
                self.assertEqual([what[0] for what in moved], ["moveto"])
                self.assertAlmostEqual(float(moved[0][1]), 0.25, delta=0.02)
                bar.destroy()

    def test_the_bar_of_a_page_does_not_change_the_page(self):
        # a low control and two high ones in a row. Where the first two just fit beside each other, a page that is narrower by its
        # bar puts the two high ones into one line and is lower: it fitted, lost the bar, needed it again, and never came to rest;
        # whatever waited for the window to be drawn, a hint for one, waited for good
        root = tk_root(self)
        theme.apply(root)
        answers, fit = [], widgets.ScrollPage._fit

        def counted(page, event=None):
            answers.append(page)
            if len(answers) < 100:
                fit(page, event)
        with patch.object(widgets.ScrollPage, "_fit", counted):
            page = widgets.ScrollPage(root)
            row = widgets.Flow(page.inside, gap=0, line_gap=0)
            for wide, high in ((110, 20), (100, 100), (85, 100)):
                row.add(ttk.Frame(row, width=wide, height=high))
            row.pack(fill="x")
            bars = set()
            for width in range(180, 330, 2):
                answers.clear()
                page.place(x=0, y=0, width=width, height=150)
                root.update_idletasks()
                self.assertLess(len(answers), 20, f"a page {width} wide does not come to rest")
                root.update()
                bars.add(bool(page.bar.winfo_ismapped()))
                self.assertEqual(bool(page.bar.winfo_ismapped()), page.inside.winfo_reqheight() > 150, width)
            self.assertEqual(bars, {True, False})


class WindowTests(unittest.TestCase):
    def setUp(self):
        self.root = tk_root(self)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.addCleanup(i18n.set_language, "en")
        self.app = MetaPoolApp(self.root, folder.name, controller=JobController(Path(folder.name) / "jobs"), language="en")
        self.root.geometry("1000x700")
        self.root.update()

    def test_the_look_is_changed_by_its_button_and_kept(self):
        self.assertIn("Dark theme", self.app.look_button.cget("text"))
        self.app.look_button.invoke()
        self.assertEqual((theme.name(), theme.saved(self.folder)), ("dark", "dark"))
        self.assertIn("Light theme", self.app.look_button.cget("text"))
        self.app.look_button.invoke()
        self.assertEqual((theme.name(), theme.saved(self.folder)), ("light", "light"))

    def test_the_start_is_always_in_sight_and_the_stop_while_something_runs(self):
        app = self.app

        def shown(button):
            self.root.update()
            return button.winfo_ismapped() and button.winfo_rooty() + button.winfo_height() <= \
                self.root.winfo_rooty() + self.root.winfo_height()
        app._batch_samples = [(f"C:/reads/s{number}_R1.fq", f"C:/reads/s{number}_R2.fq") for number in range(30)]
        app._refresh_batch_samples()        # a long list of samples scrolls in its own table
        self.assertEqual(int(str(app.samples_tree.cget("height"))), 8)
        app._show_fold(True)
        self.assertTrue(shown(app.start_button) and shown(app.check_button))
        self.assertFalse(app.cancel_button.winfo_ismapped() or app.progress.winfo_ismapped())
        app.tabs.select(app.result_tab)
        self.assertFalse(shown(app.start_button))
        app._operation_scope = "analysis"
        app._set_busy(True, cancellable=True)
        for page in app.tabs.tabs():
            app.tabs.select(page)
            self.assertTrue(shown(app.cancel_button) and shown(app.progress), page)
            self.assertFalse(app.start_button.winfo_ismapped(), page)
        app._operation_scope = None
        app._set_busy(False)
        app.tabs.select(app.run_page)
        self.assertTrue(shown(app.start_button) and not app.cancel_button.winfo_ismapped())

    def test_the_folded_settings_are_named_in_one_line(self):
        app = self.app
        app.mode.set("MEM")
        self.assertEqual(app.more_line.get(), "min. length 11, SEG filter: yes")
        app.mode.set("Greedy")
        app.mismatches.set("5")
        app.seg.set(False)
        self.assertEqual(app.more_line.get(),
                         "min. length 11, min. score 65, mismatches 5, E-value 0.01, SEG filter: no")
        self.assertFalse(app.more_settings.winfo_manager())
        app.more_button.invoke()
        self.root.update()
        self.assertTrue(app.more_settings.winfo_ismapped())
        self.assertFalse(app._more_words.winfo_ismapped())

    def test_a_hint_opens_on_the_question_mark(self):
        hint = self.app.run_page.inside.winfo_children()[0].help
        self.assertIsInstance(hint, widgets.Help)
        hint.invoke()
        self.root.update()
        window = hint.tip.window
        self.assertTrue(window.winfo_exists())
        self.assertEqual(window.winfo_children()[0].cget("text"), self.app.batch_info.get())
        hint.tip.hide()
        self.assertIsNone(hint.tip.window)

    def test_a_page_that_fills_the_window_follows_words_that_grow(self):
        page = widgets.ScrollPage(self.app.run_page, stretch=True)
        page.place(x=0, y=0, width=300, height=120)
        words = tk.StringVar(value="one line")
        ttk.Label(page.inside, textvariable=words).pack(anchor="w")
        ttk.Frame(page.inside).pack(fill="both", expand=True)
        for text, scrolls in (("one line", False), ("a line\n" * 20, True), ("one line", False)):
            words.set(text)
            for _ in range(4):
                self.root.update()
            self.assertEqual(bool(page.bar.winfo_ismapped()), scrolls, text[:10])
        self.assertGreaterEqual(page.inside.winfo_height(), 119)

    def test_what_appears_in_a_full_page_is_seen(self):
        # pack gives nothing to what comes last in a frame without room, and says nothing: the page has to ask for more itself
        page = widgets.ScrollPage(self.app.run_page, stretch=True)
        page.place(x=0, y=0, width=300, height=120)
        ttk.Label(page.inside, text="a line\n" * 20).pack(anchor="w")
        late = ttk.Label(page.inside, text="a warning")
        for _ in range(4):
            self.root.update()
        late.pack(anchor="w")
        for _ in range(4):
            self.root.update()
        self.assertTrue(late.winfo_ismapped())
        self.assertEqual(late.winfo_height(), late.winfo_reqheight())
        self.assertEqual(page.inside.winfo_height(), page.inside.winfo_reqheight())
        late.pack_forget()
        for _ in range(4):
            self.root.update()
        self.assertEqual(page.inside.winfo_height(), page.inside.winfo_reqheight())

    def test_small_turns_of_a_touchpad_add_up_to_a_step(self):
        # a touchpad sends many small turns; each was rounded to nothing and the page stood still
        from types import SimpleNamespace
        page = widgets.ScrollPage(self.app.run_page)
        page.place(x=0, y=0, width=300, height=120)
        ttk.Label(page.inside, text="a line\n" * 40).pack(anchor="w")
        for _ in range(4):
            self.root.update()
        steps = []
        page.scroll = steps.append
        turn = lambda delta, num=0: page.wheel(SimpleNamespace(widget=page.inside, delta=delta, num=num))  # noqa: E731
        for delta in (-30, -30, -30):
            self.assertEqual(turn(delta), "break")
        self.assertEqual(sum(steps), 0)
        turn(-30)
        self.assertEqual(sum(steps), 1)             # down by one, as one notch of a wheel
        for delta in (-100, 60, 60):                # turned back: what was left of the other way is forgotten
            turn(delta)
        self.assertEqual(sum(steps), 0)
        turn(240)
        self.assertEqual(sum(steps), -2)
        turn(0, 5), turn(0, 4)                      # X11's wheel buttons
        self.assertEqual(steps[-2:], [1, -1])

    def test_nothing_is_promised_before_there_is_a_job(self):
        app = self.app
        app._operation_scope, app._run_id = "analysis", None
        app._tick(force=True)
        self.assertNotIn("resumed", app.progress_note.get())
        app._run_id = "20261223-000000-0123456789ab"
        app._tick(force=True)
        self.assertIn("can be resumed", app.progress_note.get())
        app._operation_scope = None

    def test_a_closed_result_cannot_be_compared(self):
        app = self.app
        app._result_base = ({"run_id": "earlier"}, Path(self.folder))
        app._clear_result("closed")
        self.assertIsNone(app._result_base)
        app._select_result_sample()         # nothing is open: nothing happens

    def test_a_sample_added_again_is_measured_again(self):
        reads = Path(self.folder) / "s_R1.fq"
        reads.write_bytes(b"x" * 10)
        self.app._set_samples([(str(reads), None)])
        first = self.app._sample_size((str(reads), None))
        reads.write_bytes(b"x" * (3 << 20))
        self.assertEqual(self.app._sample_size((str(reads), None)), first)
        self.app._set_samples([])
        self.app._set_samples([(str(reads), None)])
        self.assertNotEqual(self.app._sample_size((str(reads), None)), first)

    def test_every_menu_entry_opens_its_page(self):
        for page, button in self.app._nav_buttons.items():
            button.invoke()
            self.root.update()
            self.assertEqual(self.app.tabs.select(), page)
            self.assertEqual([str(other.cget("style")) == "NavOn.TButton" for other in self.app._nav_buttons.values()],
                             [other is button for other in self.app._nav_buttons.values()])


if __name__ == "__main__":
    unittest.main()
