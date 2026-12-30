"""Parts of the windows of MetaPool, MetaCleaner and MetaGenus: blocks, «?» hints, rows that wrap, tables.

Each is a plain ttk frame or button in the styles of gui/theme.py. Texts arrive already translated, lengths in dots of the
design: the parts here give them to Tk through ``px``.
"""

from __future__ import annotations

import tkinter as tk
from tkinter import font as tkfont, ttk
from typing import Callable

from metapool.gui import smooth, theme
from metapool.gui.theme import px


class Tip:
    """A hint beside a widget: shown while the mouse rests on it or it has the keyboard focus."""

    DELAY_MS = 350
    WIDTH = 420

    def __init__(self, widget: tk.Misc, text, *, on_focus: bool = False):
        """``text``: a string, a Tk variable, or a function of the pointer's event (None or "": no hint)."""
        self.widget, self.text = widget, text
        self.window: tk.Toplevel | None = None
        self._waiting: str | None = None
        self._shown = None
        widget.bind("<Enter>", self._wait, add="+")
        widget.bind("<Leave>", self.hide, add="+")
        widget.bind("<Button-1>", self.hide, add="+")
        widget.bind("<Destroy>", self.hide, add="+")
        widget.bind("<Unmap>", self.hide, add="+")
        if callable(text):
            widget.bind("<Motion>", self._moved, add="+")
            for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>", "<KeyPress>"):     # other rows come under it
                widget.bind(sequence, self.hide, add="+")
        if on_focus:
            widget.bind("<FocusIn>", self._wait, add="+")
            widget.bind("<FocusOut>", self.hide, add="+")

    def words(self, event=None) -> str:
        if isinstance(self.text, tk.Variable):
            return str(self.text.get())
        return (self.text(event) or "") if callable(self.text) else self.text

    def _moved(self, event) -> None:
        if self.words(event) != self._shown:
            self.hide()
            self._wait(event)

    def _wait(self, event=None) -> None:
        self._cancel()
        words = self.words(event)
        self._shown = words
        if words:
            place = (event.x_root, event.y_root) if callable(self.text) and event is not None else None
            self._waiting = self.widget.after(self.DELAY_MS, lambda: self.show(words, place))

    def _cancel(self) -> None:
        if self._waiting is not None:
            try:
                self.widget.after_cancel(self._waiting)
            except tk.TclError:
                pass
            self._waiting = None

    def show(self, words: str | None = None, place: tuple[int, int] | None = None) -> None:
        self._cancel()
        words = self.words() if words is None else words
        self._close()
        if not words or not self.widget.winfo_exists():
            return
        window = self.window = tk.Toplevel(self.widget)
        window.withdraw()
        window.overrideredirect(True)
        label = tk.Label(window, text=words, justify="left", wraplength=px(self.WIDTH), padx=px(12), pady=px(9), borderwidth=0,
                         font=theme.font(self.widget, 9))
        theme.paint(label, background="tip", foreground="tip_text")
        label.pack()
        window.update_idletasks()
        if self.window is not window or not window.winfo_exists():
            # Tk answered waiting events while it drew the hint, and one of them closed this hint or opened it
            # anew (the pointer left the control, the keyboard went elsewhere, the page was left).
            if self.window is window:
                self.window = None
            return
        width, height = window.winfo_reqwidth(), window.winfo_reqheight()
        if place is None:
            x, y = self.widget.winfo_rootx() - px(12), self.widget.winfo_rooty() + self.widget.winfo_height() + px(6)
            above = self.widget.winfo_rooty() - height - px(6)
        else:
            x, y, above = place[0] + 12, place[1] + 18, place[1] - height - 8       # beside the pointer, which is not larger
        left, top, right, bottom = smooth.screen(self.widget, x, y)
        x = max(left + 4, min(x, right - width - 8))
        if y + height > bottom - 8:
            y = max(top + 4, above)
        window.geometry(f"+{x}+{y}")
        smooth.show(window, focus=False)

    def _close(self) -> None:
        if self.window is not None:
            try:
                self.window.destroy()
            except tk.TclError:
                pass
            self.window = None

    def hide(self, _=None) -> None:
        self._cancel()
        self._close()
        self._shown = None


class Help(ttk.Button):
    """A small «?»: its hint opens under the mouse, on a click and with the keyboard.
    ``ground``: where it lies, as the styles begin (theme.GROUNDS)."""

    def __init__(self, parent: tk.Misc, text, *, ground: str = ""):
        super().__init__(parent, text="?", style=f"{ground}Help.TButton", cursor="question_arrow", command=self._click)
        self.tip = Tip(self, text, on_focus=True)

    def _click(self) -> None:
        self.tip.show()


class Words(ttk.Label):
    """A text that wraps at the width it is given (pack it with fill="x" or grid it with sticky="ew")."""

    def __init__(self, parent: tk.Misc, *, first: int = 600, **options):
        super().__init__(parent, wraplength=px(first), justify="left", **options)
        self.bind("<Configure>", self._fit, add="+")

    def _fit(self, event) -> None:
        width = max(120, event.width - 2)
        if abs(int(float(str(self.cget("wraplength")))) - width) > 1:
            self.configure(wraplength=width)


class Flow(ttk.Frame):
    """A row of controls that goes on in the next line when the window is narrow (or the language long)."""

    def __init__(self, parent: tk.Misc, *, gap: int = 8, line_gap: int = 6, side: str = "left", style: str = "TFrame"):
        super().__init__(parent, style=style)
        self.gap, self.line_gap, self.side = px(gap), px(line_gap), side
        self.items: list[tuple[tk.Misc, int]] = []
        self.hidden: set[str] = set()
        self._size = self._asked = None
        self._waiting: str | None = None
        self.bind("<Configure>", lambda event: self._lay(event.width), add="+")
        self.bind("<Destroy>", lambda event: self._forget() if event.widget is self else None, add="+")

    def add(self, widget: tk.Misc, *, gap: int | None = None) -> tk.Misc:
        """``gap``: the space before it, when it is not the first of its line."""
        self.items.append((widget, self.gap if gap is None else px(gap)))
        widget.bind("<Configure>", lambda _: self._changed(), add="+")
        if self._waiting is None:       # once, when all its controls are there
            self._waiting = self.after_idle(self._first)
        return widget

    def _first(self) -> None:
        self._waiting = None
        self._changed()

    def _forget(self) -> None:
        if self._waiting is not None:
            self.after_cancel(self._waiting)
            self._waiting = None

    def show(self, widget: tk.Misc, shown: bool) -> None:
        """Take a control out of the row, or put it back in its place."""
        if shown == (str(widget) in self.hidden):
            (self.hidden.discard if shown else self.hidden.add)(str(widget))
            if not shown:
                widget.place_forget()
            self._size = None
            self._changed()

    def _changed(self) -> None:
        try:
            wanted = [widget.winfo_reqwidth() for widget, _ in self._shown()]
        except tk.TclError:
            return      # a control was destroyed with the window
        if self._size is None or self._size[1] != wanted:
            self._lay(self.winfo_width())

    def _shown(self) -> list[tuple[tk.Misc, int]]:
        return [item for item in self.items if str(item[0]) not in self.hidden]

    def _lay(self, width: int) -> None:
        items = self._shown()
        try:
            sizes = [(widget.winfo_reqwidth(), widget.winfo_reqheight()) for widget, _ in items]
        except tk.TclError:
            return
        if not sizes:
            return
        whole = sum(size[0] for size in sizes) + sum(gap for _, gap in items[1:])
        self._size = (width, [size[0] for size in sizes])
        room = width if width > 1 else whole
        lines: list[list[int]] = []
        used = 0
        for index, (own, _) in enumerate(sizes):
            gap = items[index][1]
            if lines and used + gap + own <= room:
                lines[-1].append(index)
                used += gap + own
            else:
                lines.append([index])
                used = own
        y = 0
        for line in lines:
            tall = max(sizes[index][1] for index in line)
            length = sum(sizes[index][0] for index in line) + sum(items[index][1] for index in line[1:])
            x = room - length if self.side == "right" else 0
            for place, index in enumerate(line):
                own, high = sizes[index]
                x += items[index][1] if place else 0
                items[index][0].place(x=x, y=y + (tall - high) // 2, width=own, height=high)
                x += own
            y += tall + self.line_gap
        wanted = (min(whole, room) if width > 1 else whole, y - self.line_gap)
        if self._asked != (wanted[1], whole):
            self._asked = (wanted[1], whole)
            self.configure(height=wanted[1], width=whole)


PAGE = (20, 18, 20, 6)      # around the blocks of a page
GAP = 14                    # below each block


def rule(parent: tk.Misc) -> ttk.Frame:
    """A line across a block (pack)."""
    line = ttk.Frame(parent, style="Line.TFrame", height=1)
    line.pack(fill="x")
    return line


class Block(ttk.Frame):
    """A part of a page: a frame, above in it a band with the title, a «?» and the tools of the block (``tools``, a row that
    goes on in the next line), below it ``body``. Without a title the band is there for the caller (``head``)."""

    BAND = 36       # the height of the band, with tools and without

    def __init__(self, parent: tk.Misc, title: str | None = None, *, help=None, padding=(14, 12, 14, 14)):
        super().__init__(parent, style="Line.TFrame", padding=1)
        self.head = ttk.Frame(self, style="Head.TFrame", padding=px(14 if title else 0, 0, 8, 0))
        self.head.pack(fill="x")
        ttk.Frame(self.head, style="Head.TFrame", width=0, height=px(self.BAND)).pack(side="left")
        self.help: Help | None = None
        if title:
            self.title = ttk.Label(self.head, text=title, style="Title.TLabel")
            self.title.pack(side="left")
            if help is not None:
                self.help = Help(self.head, help, ground="Head.")
                self.help.pack(side="left", padx=px(5, 0))
        self._tools: Flow | None = None
        rule(self)
        self.body = ttk.Frame(self, padding=px(*padding) if padding else 0)
        self.body.pack(fill="both", expand=True)

    @property
    def tools(self) -> Flow:
        """The row at the right of the band; its buttons are Head.TButton."""
        if self._tools is None:
            self._tools = Flow(self.head, side="right", gap=6, line_gap=5, style="Head.TFrame")
            self._tools.pack(side="right", fill="x", expand=True, padx=px(16, 0), pady=px(5))
        return self._tools

    def tool(self, text: str, command: Callable[[], None], *, gap: int | None = None, **options) -> ttk.Button:
        button = ttk.Button(self.tools, text=text, command=command, style="Head.TButton", **options)
        return self.tools.add(button, gap=gap)


def _room(button: ttk.Radiobutton, label: str) -> int:
    """The width of a choice whose letters are thicker while it is the chosen one (ttk asks for a width only once)."""
    root = button._root()
    thick = tkfont.Font(root=root, font=theme.strong_font(button)).measure(label)
    return button.winfo_reqwidth() + max(0, thick - tkfont.nametofont("TkDefaultFont", root=root).measure(label))


def segments(parent: tk.Misc, variable: tk.Variable, choices, command: Callable[[], None] | None = None) -> ttk.Frame:
    """One of two or three, all in sight and joined: ``choices`` are (value, label)."""
    row = ttk.Frame(parent)
    row.buttons = []
    for place, (value, label) in enumerate(choices):
        end = "First" if place == 0 else "Last" if place == len(choices) - 1 else "Middle"
        row.buttons.append(ttk.Radiobutton(row, text=label, variable=variable, value=value, style=f"{end}.Segment.TRadiobutton",
                                           **({"command": command} if command else {})))
    x, high = 0, max(button.winfo_reqheight() for button in row.buttons)
    for button, (_value, label) in zip(row.buttons, choices):
        wide = _room(button, label)
        button.place(x=x, y=0, width=wide, height=high)
        x += wide - 1                               # one line between two
    row.configure(width=x + 1, height=high)

    def show(*_) -> None:
        """The edge of the chosen one lies above its neighbour's."""
        for button, (value, _label) in zip(row.buttons, choices):
            if button.winfo_exists() and str(variable.get()) == str(value):
                button.lift()
    trace = variable.trace_add("write", show)
    row.bind("<Destroy>", lambda event: variable.trace_remove("write", trace) if event.widget is row else None)
    show()
    return row


def tabs(parent: tk.Misc, variable: tk.Variable, choices, command: Callable[[], None] | None = None) -> ttk.Frame:
    """The parts of a block, chosen in its band: ``choices`` are (value, label)."""
    row = ttk.Frame(parent, style="Head.TFrame")
    row.buttons = []
    row.rowconfigure(0, weight=1)
    for place, (value, label) in enumerate(choices):
        button = ttk.Radiobutton(row, text=label, variable=variable, value=value, style="Tab.TRadiobutton",
                                 **({"command": command} if command else {}))
        button.grid(row=0, column=place, sticky="nsew")
        row.columnconfigure(place, minsize=_room(button, label))
        row.buttons.append(button)
    return row


def auto_scroll(bar: ttk.Scrollbar) -> Callable:
    """The scroll command of a view whose bar shows only when there is something to scroll (grid)."""
    def show(first, last) -> None:
        if float(first) <= 0.0 and float(last) >= 1.0:
            bar.grid_remove()
        else:
            bar.grid()
        bar.set(first, last)
    return show


def framed(parent: tk.Misc, *, edge: bool = True, across: bool = False, make=ttk.Treeview, **options) -> tuple[ttk.Frame, ttk.Treeview]:
    """A Treeview with a scroll bar that shows when needed: (its frame, the table); its columns are the caller's.
    ``edge``: a line around it; a table that goes from edge to edge of its block has the block's.
    ``across``: it may have more columns than the window is wide, and scrolls to them."""
    frame = ttk.Frame(parent, style="Line.TFrame", padding=1) if edge else ttk.Frame(parent)
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(0, weight=1)
    options.setdefault("show", "headings")
    tree = make(frame, **options)
    bar = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
    tree.grid(row=0, column=0, sticky="nsew")
    bar.grid(row=0, column=1, sticky="ns")
    tree.configure(yscrollcommand=auto_scroll(bar))
    if across:
        below = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
        below.grid(row=1, column=0, sticky="ew")
        tree.configure(xscrollcommand=auto_scroll(below))
    return frame, tree


class Table(ttk.Treeview):
    """A Treeview whose columns fit it: those that stretch share the room that is left, wide or narrow, in proportion to
    their widths (Tk itself cuts the last ones off when the table opens narrow), and none is narrower than its title, which
    has another length in every language. ``columns``: (name, title, width, anchor, stretch); one that does not stretch holds
    numbers, dates or a word and shows them whole: its width is for the widest of them.
    ``bars``: each row has a bar at the right of its first column (``theme.bar``); ttk shows a picture only in the tree's own
    column, so the first one is «#0» then, and what it says is the row's ``text``.
    ``spare``: {a column: the least width it is worth showing with}: they are left out, the first of them first, while the table
    is too narrow for all. The others keep room for their titles, and those that stretch for ``NAME`` dots of a name, beside the
    bar too. A hint under the mouse says what has no room: a cut text whole, the columns left out (``about``: another hint, a
    function of the pointer's event)."""

    NAME = 100
    WRITTEN = ("0" * 20, 140), ("2026-12-28 20:08", 101)      # what the numbers and the dates take in the design's own font

    def __init__(self, parent: tk.Misc, *, columns, bars: bool = False, spare: dict[str, int] | None = None,
                 about: Callable | None = None, **options):
        columns = [("#0" if bars and not place else name, *rest) for place, (name, *rest) in enumerate(columns)]
        if bars:
            options.update(show=("tree", "headings"), style="Bars.Treeview")
        super().__init__(parent, columns=[name for name, *_ in columns if name != "#0"], **options)
        self._plain, self._small = (tkfont.Font(root=self, font=ttk.Style(self).lookup(style, "font") or "TkDefaultFont")
                                    for style in ("Treeview", "Treeview.Heading"))
        # letters do not grow in step with the dots of the design: a digit is 7 of them wide at its own size and 9, not 8.4, at 1.2,
        # and Linux has other fonts, some with hyphens as wide as digits; a date lost its last digit in both
        wider = max(px(1000) / 1000, *(self._plain.measure(text) / wide for text, wide in self.WRITTEN))
        self._widths = {name: px(width) if stretch else round((width - 8) * wider) + theme.cell()
                        for name, _title, width, _anchor, stretch in columns}
        self._stretch = [name for name, *_, stretch in columns if stretch]
        self._spare = {name: px(width) for name, width in (spare or {}).items()}
        self._least = {name: min(px(self.NAME) + theme.cell(), self._widths[name]) for name in self._stretch} | self._spare
        if bars:
            self._least["#0"] = px(self.NAME) + theme.cell() + sum(px(*theme.BAR[::2]))
        self._hidden: tuple = ()
        self._fitted = None
        for name, title, _width, anchor, stretch in columns:
            self.heading(name, text=title, anchor=anchor)
            self.column(name, width=self._widths[name], minwidth=min(self._widths[name], px(60)), anchor=anchor, stretch=stretch)
        self.bind("<Configure>", lambda _: self.fit(), add="+")
        self.tip = Tip(self, about or self._unseen)

    def delete(self, *items) -> None:
        self.tip.hide()         # the row under the mouse may be another one now
        super().delete(*items)

    def _unseen(self, event) -> str:
        """What the row under the mouse says and the table has no room for."""
        row = self.identify_row(event.y) if event is not None else ""
        if not row:
            return ""
        shown = [name for name in self._widths if name == "#0" or name in self["displaycolumns"]]
        said = [f"{self.heading(name, 'text').rstrip(' ▲▼')}: {self.set(row, name)}" for name in self._spare     # sorted by it
                if name not in shown and name not in self._hidden and self.set(row, name)]
        place = self.identify_column(event.x)
        column = "#0" if place == "#0" else self.column(place, "id") if place else shown[0]
        text = str(self.item(row, "text") if column == "#0" else self.set(row, column))
        room = self.column(column, "width") - theme.cell()
        if column == "#0":
            room -= sum(int(self.tk.call("image", "width", picture)) for picture in self.tk.splitlist(self.item(row, "image"))[:1])
        return "\n".join([text] * (self._plain.measure(text) > room) + said)

    def retitle(self, name: str, title: str) -> None:
        self.heading(name, text=title)
        self.fit()

    def hide(self, *names: str) -> None:
        """Show every column but these."""
        self._hidden = names
        self._show([name for name in self._widths if name not in names])
        self.fit()

    def _show(self, names) -> None:
        names = [name for name in self["columns"] if name in names]
        if list(self["displaycolumns"]) != names:
            self.configure(displaycolumns=names)

    def fit(self) -> None:
        there = [name for name in self._widths if name not in self._hidden]
        least = {name: max(self._small.measure(self.heading(name, "text")) + theme.cell() + 1, self._least.get(name, 0)) for name in there}
        if self.winfo_width() <= 1 or self._fitted == (self.winfo_width(), least):
            return
        self._fitted = self.winfo_width(), least
        for name in self._spare:
            if sum(max(room, 0 if one in self._stretch else self._widths[one]) for one, room in least.items()) > self.winfo_width():
                least.pop(name, None)
        sizes = self._share(least)
        self._show(sizes)
        for name, width in sizes.items():
            self.column(name, width=width)

    def _share(self, least: dict[str, int]) -> dict[str, int]:
        """The widths of these columns; ``least``: what the title of each needs."""
        sizes = {name: max(self._widths[name], least[name]) for name in least if name not in self._stretch}
        room, waiting = self.winfo_width() - sum(sizes.values()), {name: self._widths[name] for name in least if name in self._stretch}
        while waiting:
            whole = sum(waiting.values())
            tight = [name for name, width in waiting.items() if room * width // whole < least[name]]
            for name in tight or list(waiting):
                sizes[name] = least[name] if tight else room * waiting[name] // whole
            if not tight:
                break
            room -= sum(least[name] for name in tight)
            waiting = {name: width for name, width in waiting.items() if name not in tight}
        return sizes


def table(parent: tk.Misc, columns, *, height: int, edge: bool = True, **options) -> tuple[ttk.Frame, Table]:
    """A ``Table`` in its frame."""
    return framed(parent, edge=edge, make=Table, columns=columns, height=height, **options)


def _said(text) -> dict:
    return {"textvariable": text} if isinstance(text, tk.Variable) else {"text": text}


def foot(parent: tk.Misc, text) -> Words:
    """A text under a line below the table of a block (made before the table is packed, which gives way to it)."""
    room = ttk.Frame(parent, padding=px(14, 8, 14, 9))
    room.pack(side="bottom", fill="x")
    ttk.Frame(parent, style="Line.TFrame", height=1).pack(side="bottom", fill="x")
    words = Words(room, style="Muted.TLabel", **_said(text))
    words.pack(fill="x")
    return words


class Empty(Words):
    """What an empty table says in the middle of it: what to add, and how. ``see()`` after its rows have changed."""

    def __init__(self, tree: ttk.Treeview, text):
        super().__init__(tree, style="Muted.TLabel", anchor="center", **_said(text))
        self.configure(justify="center")
        self.tree = tree
        self.see()

    def see(self) -> None:
        if self.tree.get_children():
            self.place_forget()
        else:       # below the titles of the columns
            self.place(relx=0.5, rely=0.5, y=px(13), relwidth=0.8, anchor="center")


def field(row: Flow, label: str, make: Callable[[tk.Misc], tk.Misc], hint=None) -> tk.Misc:
    """A setting in a row: its name and «?» above, below them the control that ``make(cell)`` returns."""
    cell = ttk.Frame(row)
    head = ttk.Frame(cell)
    head.pack(anchor="w", pady=px(0, 3))
    ttk.Label(head, text=label).pack(side="left")
    if hint:
        Help(head, hint).pack(side="left", padx=px(2, 0))
    control = make(cell)
    control.pack(anchor="w")
    row.add(cell)
    return control


def numbers(parent: tk.Misc, keys) -> tuple[ttk.Frame, dict[str, tuple[tk.StringVar, tk.StringVar]]]:
    """The main numbers of a result in one line: (their row, {key: (the number, what it is)})."""
    row, found = ttk.Frame(parent), {}
    for place, key in enumerate(keys):
        if place:
            ttk.Frame(row, style="Line.TFrame", width=1).pack(side="left", fill="y", padx=px(22), pady=px(3))
        cell = ttk.Frame(row)
        cell.pack(side="left")
        value, label = found[key] = tk.StringVar(), tk.StringVar()
        ttk.Label(cell, textvariable=value, style="Number.TLabel").pack(anchor="w")
        ttk.Label(cell, textvariable=label, style="Muted.TLabel").pack(anchor="w")
    return row, found


def room_for(tree: ttk.Treeview, title: str, values=()) -> int:
    """The width a column needs for its title and for these values."""
    style = ttk.Style(tree)
    small, plain = (tkfont.Font(root=tree, font=style.lookup(name, "font") or "TkDefaultFont") for name in ("Treeview.Heading", "Treeview"))
    return max([small.measure(title), *map(plain.measure, values)]) + theme.cell() + 1


def align(tree: ttk.Treeview) -> None:
    """The titles of a table's columns stand over their values."""
    for column in ("#0", *tree.cget("columns")):
        tree.heading(column, anchor=str(tree.column(column, "anchor")) or "w")


class ScrollPage(ttk.Frame):
    """A page that scrolls when the window is too low for it; what it shows goes into ``inside``."""

    def __init__(self, parent: tk.Misc, *, padding=(0, 0, 0, 0), stretch: bool = False):
        """``stretch``: in a window higher than the page, ``inside`` takes the whole height.
        The scroll bar has its room at the right (of the ``padding`` there) whether it shows or not. A page that gets narrower with
        its bar can get lower, for its rows break elsewhere: it would fit, lose the bar, need it again, and never come to rest."""
        super().__init__(parent, style="Page.TFrame")
        self.stretch = stretch
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0)
        theme.paint(self.canvas, background="page")
        self.bar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview, style="Page.Vertical.TScrollbar")
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.bar.grid(row=0, column=1, sticky="ns")
        self.bar.grid_remove()
        wide = self.bar.winfo_reqwidth()
        self.columnconfigure(1, minsize=wide)
        left, top, right, bottom = px(*padding)
        self.canvas.configure(yscrollcommand=self.bar.set)
        # With ``stretch`` ``inside`` lies in a row that is at least as high as the canvas. Grid itself asks for a higher one
        # when the page needs it: a height given to ``inside`` would hide what appears in a full page.
        self._sheet = ttk.Frame(self.canvas, style="Page.TFrame") if stretch else self.canvas
        self.inside = ttk.Frame(self._sheet, style="Page.TFrame", padding=(left, top, max(0, right - wide), bottom))
        if stretch:
            self._sheet.columnconfigure(0, weight=1)
            self.inside.grid(sticky="nsew")
        shown = self._sheet if stretch else self.inside
        self._window = self.canvas.create_window(0, 0, window=shown, anchor="nw")
        shown.bind("<Configure>", self._fit)
        self.canvas.bind("<Configure>", lambda event: (self.canvas.itemconfigure(self._window, width=event.width),
                                                       self._fit()))
        self._turned = 0        # what the wheel has turned since the last whole step

    def _fit(self, _=None) -> None:
        wanted, room = self.inside.winfo_reqheight(), self.canvas.winfo_height()
        if self.stretch:
            self._sheet.rowconfigure(0, minsize=room)
        self.canvas.configure(scrollregion=(0, 0, 1, wanted))
        needed = wanted > room > 1
        if needed and not self.bar.winfo_ismapped():
            self.bar.grid()
        elif not needed and self.bar.winfo_ismapped():
            self.bar.grid_remove()
            self.canvas.yview_moveto(0)

    def holds(self, widget) -> bool:
        while widget is not None:
            if widget is self.inside or widget is self.canvas:
                return True
            widget = getattr(widget, "master", None)
        return False

    def wheel(self, event) -> str | None:
        """The mouse wheel over the page (never over a table with rows of its own to scroll)."""
        if not self.holds(event.widget) or isinstance(event.widget, ttk.Treeview) and event.widget.yview() != (0.0, 1.0):
            return None
        if not event.delta:
            self.scroll({4: -1, 5: 1}.get(event.num, 0))
            return "break"
        # a touchpad and a fine wheel send many small turns; each alone was less than a step and was lost
        if self._turned * event.delta < 0:
            self._turned = 0
        self._turned += event.delta
        steps = int(self._turned / 120)
        self._turned -= steps * 120
        self.scroll(-steps)
        return "break"

    def scroll(self, steps: int) -> None:
        if self.bar.winfo_ismapped():       # nothing to scroll when the page fits
            self.canvas.yview_scroll(steps, "units")


class MenuEntry:
    """An entry of a menu with the ``state`` and ``instate`` of a ttk button (for code that greys it)."""

    def __init__(self, menu: tk.Menu, label: str, command: Callable[[], None], *, state: str = "normal"):
        menu.add_command(label=label, command=command, state=state)
        self.menu, self.index = menu, menu.index("end")

    def state(self, spec) -> None:
        for word in spec:
            if word in ("disabled", "!disabled"):
                self.menu.entryconfigure(self.index, state="disabled" if word == "disabled" else "normal")

    def instate(self, spec) -> bool:
        disabled = str(self.menu.entrycget(self.index, "state")) == "disabled"
        return all(disabled if word == "disabled" else not disabled if word == "!disabled" else False for word in spec)


def menu(parent: tk.Misc) -> tk.Menu:
    """An empty menu in the colours of the look."""
    made = tk.Menu(parent, tearoff=0, borderwidth=0, activeborderwidth=0, relief="flat")
    return theme.paint(made, background="card", foreground="text", activebackground="select", activeforeground="text",
                       disabledforeground="off_text")


def drop(button: tk.Misc, made: tk.Menu) -> None:
    """Open a menu under its button. Its grab is Tk's to release: on X11 the menu is still open here, and
    without the grab a click beside it would not close it."""
    made.tk_popup(button.winfo_rootx(), button.winfo_rooty() + button.winfo_height() + 2)
