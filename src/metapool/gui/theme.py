"""The look of the MetaPool, MetaCleaner and MetaGenus windows: light and dark, no extra packages.

A tool for the desk, not a web page: a menu at the left and a bar below on the same quiet ground, between them the page
with its blocks. A block is a frame with a band above that carries its title and its tools; the bands and the gaps say
where one block ends and the next begins. One green for the main action and for what is chosen, nowhere else. Everything
is Tk/ttk on the built-in ``clam`` theme: what has smooth corners is an image element drawn in code (gui/drawing.py), so
the behaviour and the keyboard handling of the standard widgets stay unchanged.

``PALETTE`` holds the colours in use. ``use(root, "dark")`` changes them in an open window at once: the ttk styles are set
again, the pictures redrawn in place, and the plain Tk widgets given to ``paint`` (or a table's tags given to ``tag``)
recoloured. A style names the ground it lies on, for the corners of a control show the colour around it: the plain ones
(TLabel, TButton, TEntry…) are for the body of a block and for dialogs (``card``), ``Head.…`` for the band of a block,
``Page.…`` for what lies on the page itself, ``Side.…`` for the menu and the bar below.
"""

from __future__ import annotations

import os
import tkinter as tk
from tkinter import font as tkfont, ttk
from weakref import WeakKeyDictionary

from metapool.gui import drawing

LIGHT = {
    "page": "#f6f7f5", "side": "#e8ece5", "head": "#e4e9e1", "card": "#ffffff", "line": "#c6cdc2", "field": "#ffffff",
    "field_line": "#a9b2a5", "text": "#1a1f1b", "muted": "#535b52", "accent": "#24693f", "hover": "#1c5532",
    "on_accent": "#ffffff", "soft_text": "#1c5a35", "button": "#ffffff", "button_hover": "#eef3ec",
    "nav": "#d2dad0", "nav_hover": "#dde3da", "select": "#d6e9dc", "stripe": "#f8f9f7", "off": "#edf0eb",
    "off_text": "#838b81", "ok": "#2c8a50", "warn_text": "#7a4a00", "error": "#a3372a", "blue": "#285a9b", "brand": "#24693f",
    "cleaner": "#1f6178", "genus": "#6a3d9a", "tip": "#22261f", "tip_text": "#f4f5f2", "bar": "#549c73",
    # the rows of the sample comparison: more in the samples (warm), more in the control (cool)
    "more": "#fbe3d3", "more_pale": "#fdf3ec", "less": "#d9e9f5", "less_pale": "#eef5fa",
}
DARK = {
    "page": "#121514", "side": "#1a1e1c", "head": "#2b322e", "card": "#1c201e", "line": "#414a44", "field": "#141716",
    "field_line": "#5d6861", "text": "#e7ebe5", "muted": "#a9b2a8", "accent": "#2a7f4e", "hover": "#236e43",
    "on_accent": "#ffffff", "soft_text": "#9fdab4", "button": "#333b36", "button_hover": "#3f4842",
    "nav": "#2d3530", "nav_hover": "#242a27", "select": "#28472f", "stripe": "#212623", "off": "#242927",
    "off_text": "#7d867e", "ok": "#54bd80", "warn_text": "#f0c988", "error": "#f2968a", "blue": "#7fb0ea", "brand": "#54bd80",
    "cleaner": "#6fc2dc", "genus": "#c3a2ec", "tip": "#e6e9e4", "tip_text": "#191c1a", "bar": "#3f9465",
    "more": "#4d3526", "more_pale": "#382e27", "less": "#25404f", "less_pale": "#26343c",
}
THEMES = {"light": LIGHT, "dark": DARK}
DEFAULT = "light"
SETTING = "theme"       # in work/gui-settings.json, one choice for all the programs
PALETTE = dict(LIGHT)   # the colours in use; changed in place by select()
# every length in the code of the windows is a dot of the design, and ``px`` gives it in dots of the screen. The design
# itself is small (its letters are 13 dots high), so it is drawn SIZE times larger. Not on a screen of fewer than ROOMY lines:
# there a page would no longer fit, and it is mostly a finer screen on which Windows enlarges the whole window already (125 %
# of 1080 lines leaves 864).
SIZE = 1.2
ROOMY = 1000
CELL = (13, 8)      # beside the text of a table's cell: its first column begins where the titles of the blocks do
BAR = (100, 9, 12)  # the longest bar beside a name in a table, how thick bars are, and the clear room between the two
GROUNDS = {"": "card", "Head.": "head", "Page.": "page", "Side.": "side"}      # the beginning of a style and its ground
_current = DEFAULT
_scale = 1.0        # dots of this screen to a dot of the design; found when the first style of a program is set
FAMILY = "Segoe UI"
# Segoe UI has no Chinese, Japanese or Korean letters; the Windows UI font of each.
# Linux: the fonts Ubuntu installs for them; without one Tk takes what the system has.
FAMILIES = {"zh": ("Microsoft YaHei UI", "Microsoft YaHei", "Noto Sans CJK SC"),
            "ja": ("Yu Gothic UI", "Meiryo UI", "Meiryo", "Noto Sans CJK JP"),
            "ko": ("Malgun Gothic", "Noto Sans CJK KR")}
# on Linux the desktop's own font, in the order of the usual desktops; Tk's default there may be a font without
# hinting for small letters
DESKTOP = ("Ubuntu Sans", "Ubuntu", "Adwaita Sans", "Cantarell", "Noto Sans", "Open Sans", "DejaVu Sans")


def name() -> str:
    """The look in use, «light» or «dark»."""
    return _current


def select(look: str | None) -> str:
    """Take the colours of a look without touching any window; an unknown name is the light one."""
    global _current
    _current = look if look in THEMES else DEFAULT
    PALETTE.update(THEMES[_current])
    return _current


def saved(project_root) -> str:
    from metapool.gui import i18n
    look = i18n.load_setting(project_root, SETTING, DEFAULT)
    return look if isinstance(look, str) and look in THEMES else DEFAULT


def px(*lengths: float):
    """Lengths of the design in dots of this screen: one, or a tuple of them (``padx=px(8, 0)``)."""
    sized = tuple(int(length * _scale + 0.5) for length in lengths)
    return sized[0] if len(sized) == 1 else sized


def letters(points: int) -> int:
    """The size of a font for Tk, from its points in the design (10: the usual text); below zero, for Tk then counts dots."""
    return -px(points * 96 / 72)


def _measure(root: tk.Misc) -> float:
    """How large the design is on this screen. Letters given in points grow with a finer screen by themselves, lengths in dots
    do not: a table's column then cut the last digit of a Taxid, which reads as another Taxid. On Windows «finer» is
    not seen here: it enlarges the whole window itself."""
    finer = max(1.0, root.winfo_fpixels("1i") / 96)
    return finer * (SIZE if root.winfo_screenheight() / finer >= ROOMY else 1.0)


class _Look:
    """What one Tk application keeps: its fonts, its pictures, and the plain Tk widgets that follow the palette."""

    def __init__(self, root: tk.Misc):
        global _scale
        _scale = _measure(root)
        self.root = root
        self.images: dict[str, tuple[tk.PhotoImage, object]] = {}
        self.painted: WeakKeyDictionary = WeakKeyDictionary()
        self.tags: WeakKeyDictionary = WeakKeyDictionary()
        self.elements: set[str] = set()
        self.families = frozenset(tkfont.families(root))        # asked once: a system has hundreds
        self.family, self.strong_family = FAMILY, None
        self.drawn: str | None = None       # the look the pictures have
        self.styled: tuple | None = None    # the look and the font the styles have

    def image(self, key: str, draw) -> tk.PhotoImage:
        """One picture per key; ``draw`` gives its PNG in the palette of the moment."""
        if key not in self.images:
            self.images[key] = tk.PhotoImage(master=self.root, data=draw()), draw
        return self.images[key][0]

    def redraw(self) -> None:
        """The pictures in the colours of the look, in place: what shows them needs nothing."""
        if self.drawn not in (None, _current):
            for image, draw in self.images.values():
                image.configure(data=draw())
        self.drawn = _current

    def strong(self, size: int) -> tuple:
        return (self.strong_family, letters(size)) if self.strong_family else (self.family, letters(size), "bold")


def _look(widget: tk.Misc) -> _Look:
    root = widget._root()
    look = getattr(root, "_metapool_look", None)
    if look is None:
        look = root._metapool_look = _Look(root)
    return look


def _family(look: _Look) -> str:
    """The font of the interface language: the first installed one, else the desktop's, else Tk's default."""
    from metapool.gui import i18n
    for family in FAMILIES.get(i18n.language(), ()) + (FAMILY,) + DESKTOP:
        if family in look.families:
            return family
    return tkfont.nametofont("TkDefaultFont", root=look.root).actual("family")


def font(widget: tk.Misc, size: int = 10) -> tuple:
    """The font in use, for a plain Tk widget."""
    return _look(widget).family, letters(size)


def strong_font(widget: tk.Misc, size: int = 10) -> tuple:
    return _look(widget).strong(size)


def title_font(widget: tk.Misc, size: int = 15) -> tuple:
    """The name of the program."""
    return _look(widget).strong(size)


def cell() -> int:
    """The room that a table keeps beside the text of a cell, at its two sides together."""
    return sum(px(*CELL))


def icon(widget: tk.Misc, picture: str, role: str = "muted", size: int = 20) -> tk.PhotoImage:
    """A line icon (gui/drawing.py ICONS) in a colour of the palette; it follows a change of the look."""
    return _look(widget).image(f"icon/{picture}/{role}/{size}", _drawn(picture, role, size))


def _drawn(picture: str, role: str, size: int):
    """What draws an icon in the palette of the moment."""
    return lambda: drawing.icon(picture, PALETTE[role], px(size), 1.5 * _scale)


def bar(widget: tk.Misc, share: float, top: float) -> tk.PhotoImage:
    """The picture of a bar for ``share`` where that of the largest, ``top``, is the longest; anything above zero has at least
    two dots, so what is rare is seen too."""
    room, thick, before = px(*BAR)
    length = 0 if share <= 0 or top <= 0 else max(2, min(room, round(share / top * room)))
    return _look(widget).image(f"bar/{length}", lambda: drawing.bar(before, room, thick, length, PALETTE["bar"]))


def paint(widget: tk.Misc, **roles: str) -> tk.Misc:
    """Colours of a plain Tk widget by their names in the palette: ``paint(label, background="side")``."""
    look = _look(widget)
    look.painted[widget] = {**look.painted.get(widget, {}), **roles}
    widget.configure(**{option: PALETTE[role] for option, role in roles.items()})
    return widget


def tag(tree: ttk.Treeview, tag_name: str, **roles: str) -> None:
    """Colours of a table's tag by their names in the palette."""
    _look(tree).tags.setdefault(tree, {})[tag_name] = roles
    tree.tag_configure(tag_name, **{option: PALETTE[role] for option, role in roles.items()})


def stripe(tree: ttk.Treeview) -> None:
    """Every second row of a table a little darker; call after inserting rows."""
    tag(tree, "odd", background="stripe")
    for index, item in enumerate(tree.get_children()):
        tree.item(item, tags=("odd",) if index % 2 else ())


def use(root: tk.Misc, look_name: str) -> None:
    """Show an open window in the other look."""
    select(look_name)
    look = _look(root)
    apply(root)
    for widget, roles in list(look.painted.items()):
        if widget.winfo_exists():
            widget.configure(**{option: PALETTE[role] for option, role in roles.items()})
    for tree, tags in list(look.tags.items()):
        if tree.winfo_exists():
            for tag_name, roles in tags.items():
                tree.tag_configure(tag_name, **{option: PALETTE[role] for option, role in roles.items()})
    _repaint_plain(look.root)


def _repaint_plain(root: tk.Misc) -> None:
    """The title bars, the ground of the dialogs and the lists of the combo boxes already opened."""
    waiting = [root]
    while waiting:
        widget = waiting.pop()
        waiting += widget.winfo_children()
        if isinstance(widget, tk.Toplevel) and not widget.overrideredirect():
            widget.configure(background=PALETTE["card"])
            title_bar(widget)
        elif isinstance(widget, ttk.Combobox):
            try:
                popdown = widget.tk.call("ttk::combobox::PopdownWindow", widget)
                widget.tk.call(f"{popdown}.f.l", "configure", "-background", PALETTE["field"], "-foreground",
                               PALETTE["text"], "-selectbackground", PALETTE["select"], "-selectforeground",
                               PALETTE["text"])
            except tk.TclError:
                pass
    title_bar(root)


def title_bar(window: tk.Misc) -> None:
    """Windows: the title bar follows the look (Windows 10 2004 and later; earlier ones keep theirs)."""
    if os.name != "nt":
        return
    try:
        import ctypes
        value = ctypes.c_int(1 if _current == "dark" else 0)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(int(window.wm_frame(), 16)), 20,
                                                   ctypes.byref(value), ctypes.sizeof(value))
    except (AttributeError, OSError, ValueError, tk.TclError):
        pass


class _Pictures:
    """Makes the ttk elements that are pictures, once for a window; ``_Look.redraw`` gives them the colours of another look."""

    def __init__(self, look: _Look, style: ttk.Style):
        self.look, self.style = look, style

    def _make(self, element: str, normal, others, **options) -> None:
        if element in self.look.elements:
            return
        self.look.elements.add(element)
        first = self.look.image(element, normal)
        rest = [(*names, self.look.image(f"{element}/{'/'.join(names)}", draw)) for *names, draw in others]
        self.style.element_create(element, "image", first, *rest, **options)

    def box(self, element: str, fill: str, line: str, outside: str, *, radius=4, states: tuple = (), width: int = 160,
            height: int = 40, least: int = 0, bar: str | None = None) -> None:
        """A box whose middle Tk repeats (a wide one: many small repeats are slow). ``states``: (states…, fill, line);
        colours are names in the palette; ``least``: the thickness it asks for when nothing is in it."""
        radius = px(*radius) if isinstance(radius, tuple) else px(radius)
        width, height, least = px(width, height, least)
        edge = max(int(max(radius) if isinstance(radius, tuple) else radius) + 2, 4 if bar else 0)     # a stripe is not repeated
        least = least or 2 * edge + 2

        def draw(fill_, line_):
            return lambda: drawing.box(width, height, radius, PALETTE[fill_], PALETTE[line_], PALETTE[outside],
                                       PALETTE[bar] if bar else None)
        # width and height: without them a widget asks for the whole picture's size
        self._make(element, draw(fill, line), [(*names, draw(fill_, line_)) for *names, fill_, line_ in states],
                   border=edge, sticky="nswe", width=least, height=least, padding=0)

    def mark(self, element: str, normal, *others, width: int = 0) -> None:
        """An element that is one picture (a tick box, an arrow); each is a function that draws it.
        ``width``: the place it takes, wider than the picture, which stands at its left."""
        self._make(element, normal, others, border=0, sticky="w" if width else "", **({"width": width} if width else {}))


def _around(border: str, padding: str, label: str) -> list:
    return [(border, {"sticky": "nswe", "children": [(padding, {"sticky": "nswe", "children": [
        (label, {"sticky": "nswe"})]})]})]


def apply(root: tk.Misc) -> ttk.Style:
    """Set the ttk styles of ``root``'s application in the palette of the moment; may be called again."""
    c, look = PALETTE, _look(root)
    style = ttk.Style(root)
    look.family = face = _family(look)
    if isinstance(root, (tk.Tk, tk.Toplevel)):
        root.configure(background=c["page"])
    if look.styled == (_current, face):
        return style
    look.styled = _current, face
    if "clam" in style.theme_names() and style.theme_use() != "clam":
        style.theme_use("clam")
    look.redraw()
    make = _Pictures(look, style)
    look.strong_family = "Segoe UI Semibold" if face == FAMILY and "Segoe UI Semibold" in look.families else None
    for named in ("TkDefaultFont", "TkTextFont", "TkHeadingFont", "TkMenuFont"):
        try:
            tkfont.nametofont(named, root=root).configure(family=face, size=letters(10), weight="normal")
        except tk.TclError:
            pass
    top = look.root
    for option, role in (("*Toplevel.background", "card"), ("*TCombobox*Listbox.background", "field"),
                         ("*TCombobox*Listbox.foreground", "text"), ("*TCombobox*Listbox.selectBackground", "select"),
                         ("*TCombobox*Listbox.selectForeground", "text")):
        top.option_add(option, c[role])
    top.option_add("*TCombobox*Listbox.borderWidth", 0)
    top.option_add("*TCombobox*Listbox.font", "TkDefaultFont")
    if "bindings" not in look.elements:
        look.elements.add("bindings")
        top.bind_class("Toplevel", "<Map>", lambda event: title_bar(event.widget), add="+")
        top.bind_class("Tk", "<Map>", lambda event: title_bar(event.widget), add="+")

    normal, small, strong = (face, letters(10)), (face, letters(9)), look.strong(10)
    style.configure(".", background=c["card"], foreground=c["text"], font=normal, borderwidth=0, focuscolor=c["accent"],
                    bordercolor=c["card"], lightcolor=c["card"], darkcolor=c["card"], troughcolor=c["card"],
                    selectbackground=c["select"], selectforeground=c["text"], fieldbackground=c["field"],
                    insertcolor=c["text"])
    # ---- grounds and texts
    style.configure("Line.TFrame", background=c["line"])        # a rule, and with a padding of 1 a frame around a block or a table
    for prefix, ground in GROUNDS.items():
        style.configure(f"{prefix}TFrame", background=c[ground])
        style.configure(f"{prefix}TLabel", background=c[ground], foreground=c["text"], padding=px(0, 1))
        style.configure(f"{prefix}Muted.TLabel", background=c[ground], foreground=c["muted"])
        style.configure(f"{prefix}Hint.TLabel", background=c[ground], foreground=c["muted"], font=small)
        style.configure(f"{prefix}Strong.TLabel", background=c[ground], font=strong)
    style.configure("Title.TLabel", background=c["head"], font=look.strong(11))
    style.configure("Number.TLabel", font=look.strong(14))
    style.configure("Warning.TLabel", foreground=c["warn_text"])
    style.configure("WarningHint.TLabel", foreground=c["warn_text"], font=small)
    style.configure("Side.Error.TLabel", background=c["side"], foreground=c["error"])
    style.configure("TLabelframe", background=c["card"], bordercolor=c["line"], borderwidth=1, relief="solid",
                    padding=px(12, 8))
    style.configure("TLabelframe.Label", background=c["card"], foreground=c["text"], font=strong)

    # ---- buttons: (style, ground, fill, hover, edge, text, padding, font)
    for name_, ground, fill, hover, edge, text, padding, font in (
            ("", "card", "button", "button_hover", "field_line", "text", (12, 5), normal),
            ("Small.", "card", "button", "button_hover", "field_line", "text", (9, 3), normal),
            ("Head.", "head", "button", "button_hover", "field_line", "text", (11, 3), normal),
            ("Page.", "page", "button", "button_hover", "field_line", "text", (12, 5), normal),
            ("Side.", "side", "button", "button_hover", "field_line", "text", (14, 7), normal),
            ("Accent.", "card", "accent", "hover", "accent", "on_accent", (16, 5), strong),
            ("Head.Accent.", "head", "accent", "hover", "accent", "on_accent", (13, 3), strong),
            ("Page.Accent.", "page", "accent", "hover", "accent", "on_accent", (16, 5), strong),
            ("Side.Accent.", "side", "accent", "hover", "accent", "on_accent", (24, 7), strong)):
        element = f"{name_ or 'Plain.'}face"
        make.box(element, fill, edge, ground, states=(
            ("disabled", "off", "line"), ("pressed", hover, edge), ("active", hover, edge),
            ("focus", fill, "text" if fill == "accent" else "accent")))
        style.layout(f"{name_}TButton", _around(element, "Button.padding", "Button.label"))
        style.configure(f"{name_}TButton", background=c[fill], foreground=c[text], padding=px(*padding), font=font, width=0,
                        anchor="center")
        style.map(f"{name_}TButton", background=[("disabled", c["off"]), ("active", c[hover])],
                  foreground=[("disabled", c["off_text"])], bordercolor=[])
    # the entries of the menu go from edge to edge; the open section has a stripe
    for name_, fill, bar in (("Nav.", "side", None), ("NavOn.", "nav", "ok")):
        make.box(f"{name_}face", fill, fill, fill, radius=0, width=212, bar=bar, states=(
            () if bar else (("active", "nav_hover", "nav_hover"), ("focus", "side", "field_line"))))
        style.layout(f"{name_}TButton", _around(f"{name_}face", "Button.padding", "Button.label"))
        style.configure(f"{name_}TButton", background=c[fill], foreground=c["text"], padding=px(17, 7), width=0, anchor="w",
                        font=strong if bar else normal)
        style.map(f"{name_}TButton", background=[], foreground=[("disabled", c["off_text"])])
    make.box("Tool.face", "side", "side", "side", radius=4, states=(
        ("active", "nav_hover", "nav_hover"), ("focus", "side", "field_line")))
    style.layout("Tool.TButton", _around("Tool.face", "Button.padding", "Button.label"))
    style.configure("Tool.TButton", background=c["side"], padding=px(4), width=0)
    # words that can be pressed
    for name_, ground, role, font in (("Link.", "card", "soft_text", normal), ("Help.", "card", "muted", strong),
                                      ("Head.Help.", "head", "muted", strong), ("Page.Help.", "page", "muted", strong)):
        style.layout(f"{name_}TButton", [("Button.padding", {"sticky": "nswe", "children": [
            ("Button.label", {"sticky": "nswe"})]})])
        style.configure(f"{name_}TButton", background=c[ground], foreground=c[role], padding=px(3, 0) if "Help" in name_ else 0,
                        width=0, font=font, anchor="w")
        style.map(f"{name_}TButton", background=[], foreground=[("disabled", c["off_text"]), ("focus", c["accent"]),
                                                                ("active", c["soft_text"])])
    # one of two or three, joined (the Kaiju mode, the analysis method)
    for place, radius in (("First", (4, 0)), ("Middle", (0, 0)), ("Last", (0, 4))):
        make.box(f"{place}.face", "button", "field_line", "card", radius=radius, states=(
            ("disabled", "selected", "off", "field_line"), ("disabled", "off", "line"), ("selected", "select", "accent"),
            ("active", "button_hover", "field_line"), ("focus", "button", "accent")))
        style.layout(f"{place}.Segment.TRadiobutton", _around(f"{place}.face", "Radiobutton.padding", "Radiobutton.label"))
        style.configure(f"{place}.Segment.TRadiobutton", background=c["button"], foreground=c["text"], padding=px(18, 5),
                        anchor="center", font=normal)
        style.map(f"{place}.Segment.TRadiobutton", background=[("disabled", c["off"]), ("selected", c["select"]),
                                                               ("active", c["button_hover"])],
                  foreground=[("disabled", c["off_text"]), ("selected", c["soft_text"])], font=[("selected", strong)])
    # the parts of a result: tabs in the band of its block, the open one of a piece with the body
    make.box("Tab.face", "head", "head", "head", radius=0, states=(
        ("selected", "card", "card"), ("active", "nav_hover", "nav_hover"), ("focus", "head", "field_line")))
    style.layout("Tab.TRadiobutton", _around("Tab.face", "Radiobutton.padding", "Radiobutton.label"))
    style.configure("Tab.TRadiobutton", background=c["head"], foreground=c["muted"], padding=px(16, 8), anchor="center", font=normal)
    style.map("Tab.TRadiobutton", background=[("selected", c["card"]), ("active", c["nav_hover"])],
              foreground=[("selected", c["text"])], font=[("selected", strong)])

    # ---- ticks and points, drawn on a grid of 16 dots
    def mark(radius: float, strokes: tuple, width: float, fill, line, ink):
        size = px(16)
        by = size / 16
        strokes = tuple(tuple(place * by for place in stroke) for stroke in strokes) if ink else ()
        return lambda: drawing.mark(size, radius * by, PALETTE[fill], PALETTE[line], PALETTE["card"], strokes, PALETTE[ink or "text"],
                                    width * by)

    def tick(fill, line, ink=None):
        return mark(3, ((4.0, 8.4, 6.8, 11.2), (6.8, 11.2, 12.0, 5.2)), 0.9, fill, line, ink)

    def point(fill, line, ink=None):
        return mark(7.4, ((8, 8, 8, 8),), 2.8, fill, line, ink)
    for widget, element, picture in (("Checkbutton", "Tick.box", tick), ("Radiobutton", "Point.box", point)):
        make.mark(element, picture("field", "field_line"),
                  ("disabled", "selected", picture("off", "field_line", "off_text")), ("disabled", picture("off", "line")),
                  ("selected", picture("accent", "accent", "on_accent")), ("focus", picture("field", "accent")),
                  ("active", picture("button_hover", "field_line")), width=px(24))
        style.layout(f"T{widget}", [(f"{widget}.padding", {"sticky": "nswe", "children": [
            (element, {"side": "left", "sticky": ""}), (f"{widget}.label", {"side": "left", "sticky": "nswe"})]})])
        style.configure(f"T{widget}", background=c["card"], foreground=c["text"], padding=px(0, 2))
        style.map(f"T{widget}", background=[("active", c["card"])], foreground=[("disabled", c["off_text"])])

    # ---- fields
    for prefix in ("", "Head."):
        make.box(f"{prefix or 'Card.'}field", "field", "field_line", GROUNDS[prefix], width=240, states=(
            ("disabled", "off", "line"), ("focus", "field", "accent")))
    make.box("Side.field", "side", "side", "side", states=(("focus", "side", "field_line"),))     # a choice in the menu's foot
    make.mark("Choice.arrow", _drawn("down", "muted", 16), ("disabled", _drawn("down", "off_text", 16)))
    for direction in ("up", "down"):
        make.mark(f"Spin.{direction}arrow", _drawn(direction, "muted", 12), ("disabled", _drawn(direction, "off_text", 12)))
    style.layout("TEntry", [("Card.field", {"sticky": "nswe", "children": [("Entry.padding", {"sticky": "nswe", "children": [
        ("Entry.textarea", {"sticky": "nswe"})]})]})])
    for prefix in ("", "Head.", "Side."):
        style.layout(f"{prefix}TCombobox", [(f"{prefix or 'Card.'}field", {"sticky": "nswe", "children": [
            ("Combobox.padding", {"sticky": "nswe", "children": [
                ("Choice.arrow", {"side": "right", "sticky": ""}), ("Combobox.textarea", {"sticky": "nswe"})]})]})])
    style.layout("TSpinbox", [("Card.field", {"sticky": "nswe", "children": [
        ("null", {"side": "right", "sticky": "", "children": [
            ("Spin.uparrow", {"side": "top", "sticky": "e"}), ("Spin.downarrow", {"side": "bottom", "sticky": "e"})]}),
        ("Spinbox.padding", {"sticky": "nswe", "children": [("Spinbox.textarea", {"sticky": "nswe"})]})]})])
    for name_, ground, padding in (("TEntry", "field", (8, 5)), ("TCombobox", "field", (8, 5)), ("TSpinbox", "field", (8, 5)),
                                   ("Head.TCombobox", "field", (8, 2)), ("Side.TCombobox", "side", (4, 2))):
        style.configure(name_, padding=px(*padding), foreground=c["text"], fieldbackground=c[ground], background=c[ground],
                        insertcolor=c["text"])
        style.map(name_, foreground=[("disabled", c["off_text"])], fieldbackground=[("disabled", c["off"])],
                  background=[("disabled", c["off"])], lightcolor=[], darkcolor=[], bordercolor=[])
        if name_.endswith("TCombobox"):         # a list has no text to select
            style.map(name_, selectbackground=[("disabled", c["off"]), ("readonly", c[ground])],
                      selectforeground=[("disabled", c["off_text"]), ("readonly", c["text"])])

    # ---- tables, progress, scroll bars
    left, right = px(*CELL)
    style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
    style.configure("Treeview", background=c["card"], fieldbackground=c["card"], foreground=c["text"],
                    rowheight=px(26), indicatorsize=px(9), indent=px(20))
    style.map("Treeview", background=[("selected", c["select"])], foreground=[("selected", c["text"])])
    style.configure("Treeview.Cell", padding=(left - 4, 0, right - 4, 0))      # Tk adds 4 of its own
    # a table whose first column has a bar at its right: ttk shows a picture only in the tree's own column
    style.layout("Bars.Treeview.Item", [("Treeitem.padding", {"sticky": "nswe", "children": [
        ("Treeitem.image", {"side": "right", "sticky": ""}), ("Treeitem.text", {"side": "left", "sticky": "w"})]})])
    style.configure("Bars.Treeview.Item", padding=(left, 0, right, 0))
    style.configure("Treeview.Heading", background=c["off"], foreground=c["muted"], font=small, padding=(left, px(4), right, px(4)),
                    relief="flat")
    style.map("Treeview.Heading", background=[("active", c["head"])], relief=[])
    make.box("Progress.trough", "nav", "nav", "side", radius=2, height=12, least=6)
    make.box("Progress.pbar", "ok", "ok", "nav", radius=2, height=12, least=6)
    style.layout("Horizontal.TProgressbar", [("Progress.trough", {"sticky": "we", "children": [
        ("Progress.pbar", {"side": "left", "sticky": "ns"})]})])
    style.configure("Horizontal.TProgressbar", background=c["side"])
    for prefix in ("", "Page."):
        around = GROUNDS[prefix]
        element = f"{prefix or 'Card.'}thumb"
        make.box(element, "field_line", "field_line", around, radius=3, width=12, height=120, least=10,
                 states=(("disabled", around, around), ("active", "muted", "muted")))
        style.layout(f"{prefix}Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
            (element, {"expand": 1, "sticky": "nswe"})]})])
        style.configure(f"{prefix}Vertical.TScrollbar", background=c[around], troughcolor=c[around],
                        bordercolor=c[around], lightcolor=c[around], darkcolor=c[around], width=px(10), arrowsize=px(10))
    # Tk drags what is named a thumb
    make.box("Across.thumb", "field_line", "field_line", "card", radius=3, width=120, height=12, least=10, states=(("active", "muted", "muted"),))
    style.layout("Horizontal.TScrollbar", [("Horizontal.Scrollbar.trough", {"sticky": "we", "children": [
        ("Across.thumb", {"expand": 1, "sticky": "nswe"})]})])
    style.configure("Horizontal.TScrollbar", background=c["card"], troughcolor=c["card"], bordercolor=c["card"], lightcolor=c["card"],
                    darkcolor=c["card"], width=px(10), arrowsize=px(10))
    return style
