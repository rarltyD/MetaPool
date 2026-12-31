"""The frame that the windows of MetaPool, MetaCleaner and MetaGenus share: the menu at the left with the sections,
the other programs and the state of Linux; the pages; below them the bar that says what the program does, with its buttons.

A window makes its pages in ``pages`` and gives each to ``add``; what the bar shows at a moment it says with ``offer``.
"""

from __future__ import annotations

import os
from pathlib import Path
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Callable

from metapool import kaiju_pins, display_version
from metapool.gui import i18n, icon, smooth, start, theme, widgets
from metapool.gui.i18n import t
from metapool.gui.theme import px
from metapool.platform import native


# the two parts of a name in their colours; a name is never translated
BRANDS = {"MetaPool": (("Meta", "brand"), ("Pool", "blue")), "MetaCleaner": (("Meta", "brand"), ("Cleaner", "cleaner")),
          "MetaGenus": (("Meta", "brand"), ("Genus", "genus"))}
PICTURES = {"MetaPool": None, "MetaCleaner": icon.cleaner_color, "MetaGenus": icon.genus_color}


def purpose(program: str) -> str:
    """What a program is for, in a line."""
    return {"MetaPool": t("Which organisms are in the samples, by all their reads (Kaiju)"),
            "MetaCleaner": t("Removes host DNA reads before MetaPool (Bowtie2)"),
            "MetaGenus": t("Which bacteria, eukaryotes or fungi are in the samples, by a marker gene (cutadapt, VSEARCH, ITSx)")}[program]


class Shell(ttk.Frame):
    MENU = 212          # the width of the menu; long texts make it wider
    MARGIN = 20         # around the blocks of a page

    def __init__(self, root: tk.Tk, program: str, status: tk.StringVar, *, project_root: Path, on_language: Callable[[], None],
                 on_section: Callable[[], None] | None = None):
        super().__init__(root, style="Page.TFrame")
        self.root, self.program, self.status, self.project_root = root, program, status, Path(project_root)
        self.on_section = on_section
        self.columnconfigure(2, weight=1)
        self.rowconfigure(0, weight=1)      # the page gives way in a low window, the bar never does
        self.menu = ttk.Frame(self, style="Side.TFrame")
        self.menu.grid(row=0, column=0, rowspan=3, sticky="ns")
        ttk.Frame(self, style="Line.TFrame", width=1).grid(row=0, column=1, rowspan=3, sticky="ns")
        self.pages = smooth.Pages(self, style="Page.TFrame")
        self.pages.grid(row=0, column=2, sticky="nsew")
        ttk.Frame(self, style="Line.TFrame", height=1).grid(row=1, column=2, sticky="ew")
        self._make_menu(on_language)
        self._make_bar()
        self.pages.bind("<<NotebookTabChanged>>", lambda _: self.mark())
        # Tk's class bindings turn the wheel over a readonly combobox or a spinbox into a new value:
        # scrolling the form over a field changed it. The wheel only scrolls; values change by an
        # explicit click. X11 has buttons 4 and 5 for the wheel.
        for sequence in ("<MouseWheel>",) if os.name == "nt" else ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            root.bind(sequence, self.wheel)
            for widget_class in ("TCombobox", "TSpinbox"):
                root.bind_class(widget_class, sequence, self.wheel)

    # ---------------------------------------------------------------- the menu
    def _make_menu(self, on_language) -> None:
        side = self.menu
        ttk.Frame(side, style="Side.TFrame", width=px(self.MENU), height=1).pack()
        brand = ttk.Frame(side, style="Side.TFrame")
        brand.pack(anchor="w", padx=px(16), pady=px(16))
        self._logos = [self._logo(28, PICTURES[self.program])]
        if self._logos[0]:
            theme.paint(tk.Label(brand, image=self._logos[0], borderwidth=0), background="side").pack(side="left", padx=px(0, 9))
        for word, role in BRANDS[self.program]:
            theme.paint(tk.Label(brand, text=word, font=theme.title_font(self), borderwidth=0, padx=0, pady=0),
                        foreground=role, background="side").pack(side="left")
        self.sections = ttk.Frame(side, style="Side.TFrame")
        self.sections.pack(fill="x")
        self.buttons: dict[str, ttk.Button] = {}        # {the name of a page: its entry}
        self._pictures: dict[str, str] = {}

        foot = ttk.Frame(side, style="Side.TFrame")
        foot.pack(side="bottom", fill="x", pady=px(0, 10))
        ttk.Label(foot, text=t("Other programs"), style="Side.Hint.TLabel").pack(anchor="w", padx=px(17), pady=px(0, 3))
        self.links: dict[str, ttk.Button] = {}
        for other in BRANDS:
            if other == self.program:
                continue
            self._logos.append(self._logo(18, PICTURES[other]))
            link = self.links[other] = ttk.Button(foot, text="  " + other, image=self._logos[-1], compound="left",
                                                  style="Nav.TButton", command=lambda other=other: self.open(other))
            link.pack(fill="x")
            widgets.Tip(link, purpose(other))
        ttk.Frame(foot, style="Line.TFrame", height=1).pack(fill="x", padx=px(17), pady=px(10, 9))
        row = ttk.Frame(foot, style="Side.TFrame")
        row.pack(fill="x", padx=px(17))
        self._linux_dot = theme.paint(tk.Label(row, text="●", borderwidth=0, padx=0, pady=0, font=theme.font(self, 8)),
                                      background="side", foreground="muted")
        self._linux_dot.pack(side="left", anchor="n", pady=px(3, 0))
        self.linux_text = tk.StringVar()
        ttk.Label(row, textvariable=self.linux_text, style="Side.TLabel", wraplength=px(self.MENU - 48)).pack(side="left", padx=px(7, 0))
        ttk.Label(foot, text=t("version {version}", version=display_version())
                  + (", Kaiju " + kaiju_pins.VERSION if self.program == "MetaPool" else ""),
                  style="Side.Hint.TLabel").pack(anchor="w", padx=px(17), pady=px(3, 8))
        row = ttk.Frame(foot, style="Side.TFrame")
        row.pack(fill="x", padx=px(13, 12))
        self.language_choice = tk.StringVar(value=i18n.LANGUAGES[i18n.language()])
        ttk.Label(row, image=theme.icon(self, "language", size=18), style="Side.TLabel").pack(side="left", padx=px(4, 2))
        self.language_box = ttk.Combobox(row, textvariable=self.language_choice, state="readonly", width=12,
                                         style="Side.TCombobox", values=list(i18n.LANGUAGES.values()))
        self.language_box.pack(side="left", fill="x", expand=True)
        self.language_box.bind("<<ComboboxSelected>>", lambda _: on_language())
        widgets.Tip(self.language_box, t("Language"))
        self.new_window_button = ttk.Button(row, text=t("New window"), image=theme.icon(self, "window", size=18), compound="image",
                                            style="Tool.TButton", command=lambda: self.open(self.program, another=True))
        self.new_window_button.pack(side="right")
        widgets.Tip(self.new_window_button, t("New window"))
        self.look_button = ttk.Button(row, style="Tool.TButton", compound="image", command=self.change_look)
        self.look_button.pack(side="right", padx=px(4, 0))
        widgets.Tip(self.look_button, lambda _: self.look_button.cget("text"))
        self._show_look()

    def _logo(self, size: int, picture) -> tk.PhotoImage | str:
        try:
            return tk.PhotoImage(master=self.root, data=icon.png_base64(px(size), picture))
        except tk.TclError:
            return ""

    def open(self, program: str, *, another: bool = False) -> None:
        """A window of another program, or with ``another`` a second one of this."""
        try:
            start.open_program(self.project_root, program, another=another)
            self.status.set(t("Opening a new window…") if another else t("Opening {program}…", program=program))
        except OSError as error:
            messagebox.showerror(self.program, t("{program} did not open: {error}", program=program, error=error), parent=self.root)

    def add(self, page: tk.Misc, text: str, picture: str) -> None:
        """A section: its page, and its entry in the menu."""
        self.pages.add(page, text=text)
        button = ttk.Button(self.sections, text="  " + text, style="Nav.TButton", compound="left", image=theme.icon(self, picture),
                            command=lambda: self.pages.select(page))
        button.pack(fill="x")
        self.buttons[str(page)], self._pictures[str(page)] = button, picture

    def mark(self) -> None:
        """The entry of the page in sight is marked (also after ``pages.select`` from code)."""
        shown = self.pages.select()
        for page, button in self.buttons.items():
            on = page == shown
            button.configure(style="NavOn.TButton" if on else "Nav.TButton",
                             image=theme.icon(self, self._pictures[page], "soft_text" if on else "muted"))
        if self.on_section is not None:
            self.on_section()

    def linux(self, connected: bool | None) -> None:
        """Whether Linux answers; None: it is being connected. Which runtime it is stays out of sight: the database page and
        the run log name it."""
        text, role = ((t("Connecting to Linux…"), "blue") if connected is None else
                      (t("Ready to work") if native.HERE else t("Linux connected"), "ok") if connected else
                      (t("Linux is not connected"), "warn_text"))
        self.linux_text.set(text)
        theme.paint(self._linux_dot, foreground=role)

    # ---------------------------------------------------------------- the look
    def _show_look(self) -> None:
        other = "light" if theme.name() == "dark" else "dark"
        self.look_button.configure(text=t("Light theme") if other == "light" else t("Dark theme"), image=theme.icon(self, other, size=18))

    def change_look(self) -> None:
        """Light or dark, at once and kept for the next start of every program."""
        look = "light" if theme.name() == "dark" else "dark"
        with smooth.held(self.root):
            theme.use(self.root, look)
            self._show_look()
        try:
            i18n.save_setting(self.project_root, theme.SETTING, look)
        except OSError as error:
            self.status.set(str(error))

    # ---------------------------------------------------------------- the bar
    def _make_bar(self) -> None:
        self.bar = ttk.Frame(self, style="Side.TFrame", padding=px(self.MARGIN, 10, self.MARGIN, 10))
        self.bar.grid(row=2, column=2, sticky="ew")
        self.bar.columnconfigure(0, weight=1)
        self.bar.rowconfigure(0, minsize=px(35))     # the same height with the buttons and without
        state = ttk.Frame(self.bar, style="Side.TFrame")
        state.grid(row=0, column=0, sticky="ew", padx=px(0, 18))
        state.columnconfigure(0, weight=1)
        self._words = widgets.Words(state, textvariable=self.status, style="Side.TLabel", first=500)
        self._words.grid(row=0, column=0, sticky="ew")
        self.progress = ttk.Progressbar(state, mode="determinate")
        self.progress.grid(row=1, column=0, sticky="ew", pady=px(5, 3))
        self.note = tk.StringVar()
        self._note_line = ttk.Label(state, textvariable=self.note, style="Side.Hint.TLabel")
        self._note_line.grid(row=2, column=0, sticky="w")
        self.actions = ttk.Frame(self.bar, style="Side.TFrame")
        self.actions.grid(row=0, column=1, sticky="e")
        self._offered: tuple = ()
        self._runs = False
        self.progress.grid_remove()
        self._note_line.grid_remove()

    def offer(self, *buttons: ttk.Button, running: bool = False, failed: bool = False) -> None:
        """What the bar shows now: ``buttons`` from the left to the right, the progress while something runs, and in red
        that something failed."""
        self._words.configure(style="Side.Error.TLabel" if failed else "Side.TLabel")
        if (buttons, running) == (self._offered, self._runs):
            return
        # the progress makes the bar higher and the page above it lower; other buttons change nothing else
        with smooth.held(self) if running != self._runs else smooth.drawn(self.bar, *buttons):
            for button in self.actions.winfo_children():
                button.pack_forget()
            for place, button in enumerate(buttons):
                button.pack(side="left", fill="y", padx=px(8 if place else 0, 0))
            for part, there in ((self.progress, running), (self._note_line, running), (self.actions, bool(buttons))):
                part.grid() if there else part.grid_remove()       # a frame without its last button would keep its width
            self._offered, self._runs = buttons, running

    # ---------------------------------------------------------------- the wheel
    def wheel(self, event) -> str | None:
        """The mouse wheel scrolls the page in sight."""
        page = self.pages.shown()
        return page.wheel(event) if isinstance(page, widgets.ScrollPage) else None
