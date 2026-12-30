"""The tables of the windows: columns that fit, whatever the language and the width, and the bars beside the names."""
from tkinter import font as tkfont, ttk
from types import SimpleNamespace
import unittest

import no_boxes  # noqa: F401  (a message box nobody expects fails the test)
from metapool.gui import theme, widgets
from metapool.gui.theme import px
from test_theme import sized, tk_root


def bar_of(tree, row: str) -> int:
    """The length of the bar in the picture of a row: its dots that are not clear, all in one run."""
    name = tree.item(row, "image")
    name = name[0] if isinstance(name, tuple) else name
    wide = int(tree.tk.call("image", "width", name))
    dots = [not int(tree.tk.call(name, "transparency", "get", column, 0)) for column in range(wide)]
    length = sum(dots)
    before = px(theme.BAR[2])
    assert dots == [False] * before + [True] * length + [False] * (wide - before - length), dots
    return length


def longest_bar() -> int:
    return px(theme.BAR[0])


class TableTests(unittest.TestCase):
    COLUMNS = (("name", "Name", 200, "w", True), ("count", "Count", 30, "e", False), ("path", "Path", 100, "w", True),
               ("other", "Other", 100, "w", True))

    def setUp(self):
        self.root = tk_root(self)
        theme.apply(self.root)

    def shown(self, wide: int | None = None, **options):
        """A table ``wide`` dots of the screen wide (700 of the design)."""
        frame, tree = widgets.table(self.root, options.pop("columns", self.COLUMNS), height=4, edge=False, **options)
        frame.pack(fill="both", expand=True)
        self.make(wide or px(700))
        return tree

    def make(self, wide: int) -> None:
        sized(self.root, wide, px(200))

    def widths(self, tree) -> dict[str, int]:
        columns = tree["displaycolumns"]
        columns = tree["columns"] if columns in ("#all", ("#all",)) else columns
        return {name: tree.column(name, "width") for name in (*(["#0"] if "tree" in map(str, tree["show"]) else []), *columns)}

    def room_of(self, title: str) -> int:
        face = tkfont.Font(root=self.root, font=ttk.Style(self.root).lookup("Treeview.Heading", "font"))
        return face.measure(title) + theme.cell()

    def title_room(self, tree, name: str) -> int:
        return self.room_of(tree.heading(name, "text"))

    def test_the_columns_fill_the_table_wide_and_narrow(self):
        tree = self.shown()
        for wide in (700, 1100, 420, 900):
            self.make(px(wide))
            widths = self.widths(tree)
            self.assertLessEqual(abs(sum(widths.values()) - px(wide)), 3, widths)
            if wide > 420:
                self.assertAlmostEqual(widths["name"], 2 * widths["path"], delta=3)
            else:       # no name gets less than 100 dots for its letters, or than the width that was asked for it
                self.assertEqual((widths["path"], widths["other"]), (px(100),) * 2)

    def test_no_title_is_cut_whatever_the_language_calls_it(self):
        columns = (("name", "Name", 200, "w", True), ("count", "Последовательностей", 30, "e", False),
                   ("path", "Взаимоисключающие", 20, "w", True))
        longer = "Самое длинное название столбца"
        wide = px(100) + sum(map(self.room_of, ("Name", longer, "Взаимоисключающие")))      # a font without these letters is wider
        tree = self.shown(wide, columns=columns)
        for name in ("name", "count", "path"):
            self.assertGreaterEqual(tree.column(name, "width"), self.title_room(tree, name), name)
        self.assertLessEqual(abs(sum(self.widths(tree).values()) - wide), 3)
        tree.retitle("count", longer)
        self.root.update()
        self.assertGreaterEqual(tree.column("count", "width"), self.title_room(tree, "count"))
        self.assertLessEqual(abs(sum(self.widths(tree).values()) - wide), 3)

    def test_a_hidden_column_leaves_its_room_to_the_others(self):
        tree = self.shown()
        before = self.widths(tree)
        tree.hide("other")
        self.root.update()
        self.assertEqual(list(self.widths(tree)), ["name", "count", "path"])
        self.assertLessEqual(abs(sum(self.widths(tree).values()) - px(700)), 3)
        tree.hide()
        self.root.update()
        self.assertEqual(self.widths(tree), before)

    def test_a_spare_column_is_there_only_while_it_has_room(self):
        tree = self.shown(spare={"other": 90})
        for wide, others in ((700, ["other"]), (330, []), (420, ["other"]), (300, []), (900, ["other"])):
            self.make(px(wide))
            widths = self.widths(tree)
            self.assertEqual(list(widths), ["name", "count", "path", *others], wide)
            self.assertLessEqual(abs(sum(widths.values()) - px(wide)), 3, widths)
            self.assertGreaterEqual(widths.get("other", px(90)), px(90))
        tree.hide("count")                          # and one that the window hides besides
        self.root.update()
        self.assertEqual(list(self.widths(tree)), ["name", "path", "other"])
        self.make(px(260))
        self.assertEqual(list(self.widths(tree)), ["name", "path"])
        tree.hide()
        self.make(px(900))
        self.assertEqual(list(self.widths(tree)), ["name", "count", "path", "other"])

    def test_the_names_are_read_beside_their_bars_in_a_narrow_table(self):
        """In the smallest window the bars took the whole column of the organism groups: their names were not there."""
        columns = (("name", "Name", 370, "w", True), *((f"n{place}", "A long title", 90, "e", False) for place in range(4)))
        beside = theme.cell() + longest_bar() + px(theme.BAR[2])
        tree = self.shown(px(690), columns=columns, bars=True, spare={"n2": 90})
        self.assertGreaterEqual(tree.column("#0", "width"), px(100) + beside)
        self.make(px(580))
        self.assertEqual(list(self.widths(tree)), ["#0", "n0", "n1", "n3"])
        self.assertGreaterEqual(tree.column("#0", "width"), px(100) + beside)

    def test_a_hint_says_what_the_table_has_no_room_for(self):
        tree = self.shown(columns=(("name", "Name", 200, "w", True), ("path", "Path", 200, "w", True), ("other", "Other", 100, "w", True)),
                          bars=True, spare={"other": 90})
        long = "Lineage; " * 12
        tree.insert("", "end", iid="a", text="A", values=("short", "one more"), image=theme.bar(tree, 1, 1))
        tree.insert("", "end", iid="b", text="A name that is far too long for the column beside its bar", values=(long, ""),
                    image=theme.bar(tree, 1, 2))
        self.root.update()

        def said(row: str, column: str) -> str:
            left, top, wide, high = tree.bbox(row, column)
            return tree.tip.words(SimpleNamespace(x=left + wide // 2, y=top + high // 2))
        self.assertEqual(said("a", "#0"), "")
        self.assertEqual(said("a", "path"), "")
        self.assertEqual(said("b", "#0"), "A name that is far too long for the column beside its bar")
        self.assertEqual(said("b", "path"), long)
        self.assertEqual(tree.tip.words(SimpleNamespace(x=5, y=5)), "")           # the titles
        self.assertEqual(tree.tip.words(SimpleNamespace(x=5, y=px(195))), "")     # below the rows
        self.make(px(440))
        self.assertEqual(list(self.widths(tree)), ["#0", "path"])
        self.assertEqual(said("a", "path"), "Other: one more")
        self.assertEqual(said("b", "path"), long)                                   # nothing in the column left out
        tree.hide("other")                                                         # hidden on purpose: not a word of it
        self.assertEqual(said("a", "path"), "")

    def test_a_hint_goes_with_the_rows_it_told_of(self):
        """A list read anew has another row under the mouse, and the hint of the one before stood over it."""
        tree = self.shown(px(300), about=lambda event: "the first run" if event else "")
        tree.insert("", "end", iid="a", text="A")
        tree.tip._wait(SimpleNamespace(x=5, y=50, x_root=5, y_root=50))
        self.assertIsNotNone(tree.tip._waiting)
        tree.delete("a")
        self.assertIsNone(tree.tip._waiting)
        tree.tip.show("the first run")
        self.assertIsNotNone(tree.tip.window)
        tree.delete(*tree.get_children())
        self.assertIsNone(tree.tip.window)

    def test_a_table_may_say_something_of_its_own(self):
        tree = self.shown(px(300), about=lambda event: f"at {event.y}" if event else "")
        self.assertEqual(tree.tip.words(SimpleNamespace(x=1, y=50)), "at 50")

    def test_a_bar_is_as_long_as_its_share_of_the_largest(self):
        tree = self.shown(bars=True)
        room = longest_bar()        # what is rare is seen; never longer than the room
        cases = {5: room, 2.5: round(room / 2), 1: round(room / 5), 0.001: 2, 0: 0, 9: room}
        for share in cases:
            tree.insert("", "end", iid=str(share), text="x", image=theme.bar(tree, share, 5), values=(1, "", ""))
        self.assertEqual({share: bar_of(tree, str(share)) for share in cases}, cases)
        tree.insert("", "end", iid="none", image=theme.bar(tree, 5, 0))
        self.assertEqual(bar_of(tree, "none"), 0)                       # nothing to measure against
        self.assertEqual(str(theme.bar(tree, 1, 5)), str(theme.bar(tree, 2, 10)))       # one picture for one length

    def test_near_shares_are_told_apart(self):
        tree = self.shown(bars=True)
        shares = (13.367, 11.408, 9.758, 8.233, 5.325, 4.250, 3.283, 2.842, 2.500)
        rows = [tree.insert("", "end", image=theme.bar(tree, share, shares[0])) for share in shares]
        lengths = [bar_of(tree, row) for row in rows]
        self.assertEqual(sorted(set(lengths), reverse=True), lengths)
        for share, length in zip(shares, lengths):
            self.assertAlmostEqual(length, share / shares[0] * longest_bar(), delta=0.51)

    def test_the_bar_lies_in_the_first_column_and_the_name_beside_it(self):
        """A name longer than its room ends before the bar: the text and the picture never lie on each other."""
        tree = self.shown(bars=True)
        row = tree.insert("", "end", text="W" * 200, image=theme.bar(tree, 1, 1), values=(1, "", ""))
        self.root.update()
        x, y, wide, high = tree.bbox(row, "#0")
        found = [tree.identify_element(place, y + high // 2) for place in range(x, x + wide)]
        first = found.index("image")
        self.assertEqual(set(found[first:first + longest_bar() + px(theme.BAR[2])]), {"image"})
        self.assertIn("text", found[:first])
        self.assertNotIn("text", found[first:])

    def test_the_bars_take_the_colours_of_the_look(self):
        tree = self.shown(bars=True)
        picture = theme.bar(tree, 1, 1)
        dot = lambda: "#%02x%02x%02x" % tuple(picture.get(50, 2))
        self.assertEqual(dot(), theme.LIGHT["bar"])
        theme.use(self.root, "dark")
        self.assertEqual(dot(), theme.DARK["bar"])


if __name__ == "__main__":
    unittest.main()
