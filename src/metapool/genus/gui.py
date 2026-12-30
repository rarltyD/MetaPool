"""The MetaGenus window: from the reads of the 16S gene to a report.

In the frame that the three programs share (gui/shell.py): a new analysis, the reference databases, the finished analyses.
The work is done by MetaGenus's command line inside Linux (gui/program.py). Every analysis goes to a folder of its own in
<MetaPool folder>/MetaGenus-results. What was chosen and typed stays for the next start in work/genus-window.json: the
groups of a hundred samples are not typed twice.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import fields
from datetime import datetime
import json
import os
from pathlib import Path, PurePosixPath
import re
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import uuid
import webbrowser

from metapool.genus import NAME, primers, reference, results_folder, samples as sample_table
from metapool.genus.route import Sample, Settings, out_of_range
from metapool.genus.words import GenusError, Text, number
from metapool.gui import i18n, program, smooth, theme, widgets
from metapool.gui.debug_window import size_text
from metapool.gui.i18n import t
from metapool.gui.program import linux_form, windows_path
from metapool.gui.theme import px

OPTIONS = [item for item in fields(Settings) if item.name != "pair"]
IN_SIGHT = ("primers_cut", "both_directions")  # shown without «More settings»: they depend on who made the reads
FASTQ = re.compile(r"\.(fastq|fq)(\.gz)?$", re.IGNORECASE)
SILVA = "https://ftp.arb-silva.de/current/Exports/"


class Linux(program.Linux):
    package = "genus"


def pair_names() -> dict[str, str]:
    """{the key of a pair of primers: how the window calls it}."""
    return {**{key: f"{pair.region}, {pair.names}" for key, pair in primers.PAIRS.items()}, primers.CUSTOM: t("Primers of your own")}


def sentence(text: str) -> str:
    """The texts of the settings are also the help of the command line, which begins them small."""
    return text[:1].upper() + text[1:]


def whole(setting: Text, raw: str, low: int, high: int) -> int:
    """A whole number as somebody types it, spaces between the thousands or not."""
    try:
        value = int("".join(raw.split()))
    except ValueError:
        value = None
    if value is None or not low <= value <= high:
        raise out_of_range(setting, low, high, raw.strip() or "–")
    return value


def on_this_computer(text: str) -> Path:
    """A path of a table; one the command line wrote inside Linux is of a Windows drive."""
    found = re.fullmatch(r"/mnt/([a-z])/(.*)", text) if os.name == "nt" else None
    return Path(f"{found[1].upper()}:/{found[2]}") if found else Path(text)


def finished_analyses(folder: Path) -> list[dict]:
    """What lies in the folder of results, the newest first; a folder that is no analysis does not hide the others."""
    from metapool.genus.analysis import UNFINISHED
    found = []
    for path in folder.iterdir() if folder.is_dir() else []:
        if UNFINISHED in path.name:         # its record is written before it has its name
            continue
        try:
            record = json.loads((path / "run.json").read_text(encoding="utf-8"))
            counts = [sample["counts"] for sample in record["samples"]]
            found.append({"folder": path, "name": record["name"], "when": datetime.fromisoformat(record["finished_utc"]).astimezone(),
                          "samples": len(counts), **{key: sum(count[key] for count in counts) for key in ("reads", "kept")},
                          "asvs": record["sequences"]["asvs_kept"], "pair": record["settings"]["pair"],
                          "reference": f"{record['reference']['name']} {record['reference']['version']}",
                          "changed": len(record["usual_settings_changed"])})
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(found, key=lambda one: one["when"], reverse=True)


class GenusApp(program.ProgramWindow):
    name, system = NAME, Linux

    def __init__(self, root: tk.Tk, project_root: str | Path, *, language: str | None = None, linux=None):
        self.out_folder = results_folder(project_root)
        self.references: list[dict] = []
        self.samples: list[Sample] = []
        self.finished: list[dict] = []
        self.seen: dict[int, dict] = {}         # what a check found: the numbers of a sample by its place in the list
        self.said: tuple[list, list] = [], []   # and its problems and warnings
        self._asked = self._turn = 0            # the list and the primers that were asked about, and those of now
        self._table: Path | None = None         # of the samples, for the command that runs
        self._answer: dict = {}                 # the last event of that command
        self._dialog: ReferenceDialog | None = None
        self._loading = self._unfolded = False
        self._newest = ""                       # the folder of the analysis that has just ended
        # made once: a change of the language builds the window again around them
        self.pair_key, self.reference_id = tk.StringVar(root, "V3-V4"), tk.StringVar(root)
        self.own = {key: tk.StringVar(root) for key in ("forward", "reverse", "shortest", "longest")}
        self.job_name, self.threads = tk.StringVar(root, "16S"), tk.StringVar(root, str(max(1, (os.cpu_count() or 2) - 1)))
        self.options = {item.name: tk.BooleanVar(root, item.default) if isinstance(item.default, bool) else
                        tk.StringVar(root, str(item.default)) for item in OPTIONS}
        self.marks = {"label": tk.StringVar(root), "group": tk.StringVar(root), "run": tk.StringVar(root), "control": tk.BooleanVar(root)}
        self._memory = Path(project_root) / "work" / "genus-window.json"
        self._restore()
        super().__init__(root, project_root, language=language, linux=linux)
        for key, variable in self.marks.items():
            variable.trace_add("write", lambda *_, key=key: self._mark(key))
        for variable in self.options.values():
            variable.trace_add("write", self._show_changed)
        for variable in self.own.values():
            variable.trace_add("write", self._own_typed)
        self.refresh_references()
        self.refresh_finished()

    # ---------------------------------------------------------------- layout
    def _title(self) -> str:
        return t("MetaGenus — bacteria by the 16S gene")

    def _first_words(self) -> str:
        return t("Choose the primers and the reference, and add samples.")

    def _sections(self) -> None:
        actions = self.shell.actions
        self.check_button = ttk.Button(actions, text=t("Check the reads"), command=lambda: self.start("check"), style="Side.TButton")
        self.start_button = ttk.Button(actions, text=t("Start analysis"), command=lambda: self.start("run"), style="Side.Accent.TButton")
        self.first_buttons = (self.check_button, self.start_button)
        page = self._page(t("New analysis"), "new")
        self._primers_block(page)
        self._samples_block(page)
        self._settings_block(page)
        self._references_page(self._page(t("Reference databases"), "database", scrolls=False))
        self._finished_page(self._page(t("Results"), "results", scrolls=False))
        self._show_references(self.references)
        self._show_samples()
        self._show_notes()
        self._show_changed()
        self._show_finished()

    def _primers_block(self, page: ttk.Frame) -> None:
        block = widgets.Block(page, t("Primers and reference"), help=t(
            "The primers are the two short pieces of DNA between which the 16S gene was copied; whoever made the reads knows them. "
            "The reference is a database of 16S genes with the names of their bacteria. It is prepared once, for the primers you use."))
        block.pack(fill="x", pady=px(0, widgets.GAP))
        self.idle_controls.append(block.tool(t("Prepare reference…"), self.reference_dialog))
        body, names = block.body, pair_names()
        for column, text in enumerate((t("Primers"), t("Reference"))):
            body.columnconfigure(column, weight=1, uniform="half")
            ttk.Label(body, text=text).grid(row=0, column=column, sticky="w", padx=px(28 * column, 0), pady=px(0, 3))
        self.pair_box = ttk.Combobox(body, state="readonly", values=list(names.values()))
        self.pair_box.current(list(names).index(self.pair_key.get()))
        self.pair_box.grid(row=1, column=0, sticky="ew")
        self.pair_box.bind("<<ComboboxSelected>>", lambda _: self._choose_pair())
        self.reference_box = ttk.Combobox(body, state="readonly")
        self.reference_box.grid(row=1, column=1, sticky="ew", padx=px(28, 0))
        self.reference_box.bind("<<ComboboxSelected>>", lambda _: self._choose_reference(self.reference_box.current()))
        self.pair_text, self.reference_text = tk.StringVar(), tk.StringVar()
        widgets.Words(body, textvariable=self.pair_text, style="Muted.TLabel", first=400).grid(row=2, column=0, sticky="new", pady=px(7, 0))
        self.reference_words = widgets.Words(body, textvariable=self.reference_text, style="Muted.TLabel", first=400)
        self.reference_words.grid(row=2, column=1, sticky="new", padx=px(28, 0), pady=px(7, 0))
        self.cut_button = ttk.Button(body, text=t("Cut it for them"), command=self.cut_reference)
        self.idle_controls.append(self.cut_button)
        self.own_row = widgets.Flow(body, gap=20, line_gap=8)
        for key, text, width in (("forward", t("Forward primer"), 28), ("reverse", t("Reverse primer"), 28),
                                 ("shortest", t("Letters between them, from"), 12), ("longest", t("to"), 12)):
            widgets.field(self.own_row, text, lambda cell, key=key, width=width: ttk.Entry(cell, textvariable=self.own[key], width=width))

    def _samples_block(self, page: ttk.Frame) -> None:
        block = widgets.Block(page, t("Samples"), padding=0, help=t(
            "Two files for each sample, R1 and R2, with qualities (FASTQ, .gz or not), as they came from the sequencer.\n\n"
            "Group: what is compared, for example spring and autumn.\nRun: the sequencing run or the PCR plate, if there were several.\n"
            "Negative control: a sample without material. It shows what came from the reagents and the air.\n\n"
            "A table (TSV or CSV) has a line of titles: sample, reads1, reads2, group, run, control. A table without reads1 gives the "
            "groups, the runs and the controls to samples that are in the list already."))
        block.pack(fill="x", pady=px(0, widgets.GAP))
        for text, command in ((t("Add files…"), self.add_files), (t("From folder…"), self.add_folder), (t("From table…"), self.add_table),
                              (t("Remove"), self.remove_samples), (t("Clear list"), self.clear_samples)):
            block.tool(text, command, gap=18 if command == self.remove_samples else None)
        frame, self.sample_tree = widgets.table(block.body, (
            ("name", t("Name"), 150, "w", True), ("group", t("Group"), 100, "w", True), ("run", t("Run"), 80, "w", True),
            ("control", t("Control"), 80, "w", False), ("primers", t("Primers"), 92, "e", False), ("lengths", t("Read length"), 120, "e", False),
            ("files", t("Files"), 260, "w", True)), height=5, edge=False, spare={"files": 150}, about=self._files_of)
        frame.pack(fill="x")
        self.sample_tree.bind("<<TreeviewSelect>>", lambda _: self._load_marks())
        self.sample_tree.bind("<Delete>", lambda _: self.remove_samples())
        self.sample_tree.bind("<Control-KeyPress>", self._select_all)
        self.samples_empty = widgets.Empty(self.sample_tree, t(
            "Add the files of the samples or a folder with them: R1 and R2 of each, FASTQ (also .gz)."))
        widgets.rule(block.body)
        below = ttk.Frame(block.body, padding=px(14, 9, 14, 11))
        below.pack(fill="x")
        below.columnconfigure(0, weight=1)
        row = widgets.Flow(below, gap=16)
        row.grid(row=0, column=0, sticky="ew")
        row.add(ttk.Label(row, text=t("For the chosen rows:"), style="Muted.TLabel"))
        self.mark_boxes: dict[str, ttk.Widget] = {}
        for key, text, width in (("label", t("Name"), 16), ("group", t("Group"), 12), ("run", t("Run"), 8)):
            cell = ttk.Frame(row)
            ttk.Label(cell, text=text).pack(side="left", padx=px(0, 6))
            box = ttk.Entry if key == "label" else ttk.Combobox     # a group is chosen again, not spelled again
            self.mark_boxes[key] = box(cell, textvariable=self.marks[key], width=width)
            self.mark_boxes[key].pack(side="left")
            row.add(cell)
        self.mark_boxes["control"] = row.add(ttk.Checkbutton(row, text=t("Negative control"), variable=self.marks["control"]))
        self.count_text = tk.StringVar()
        self._count_line = widgets.Words(below, textvariable=self.count_text, style="Muted.TLabel")
        self._count_line.grid(row=1, column=0, sticky="ew", pady=px(9, 0))
        self.notes = ttk.Frame(below)

    def _settings_block(self, page: ttk.Frame) -> None:
        block = widgets.Block(page, t("Settings"), help=t("The usual settings fit most data. What was changed is said in the report."))
        block.pack(fill="x", pady=px(0, widgets.GAP))
        row = widgets.Flow(block.body, gap=30, line_gap=8)
        row.pack(fill="x", pady=px(0, 10))
        widgets.field(row, t("Name of the analysis"), lambda cell: ttk.Entry(cell, textvariable=self.job_name, width=28))
        widgets.field(row, t("CPU threads"), lambda cell: ttk.Entry(cell, textvariable=self.threads, width=12))
        self.setting_words: dict[str, widgets.Words] = {}
        texts = {item.name: sentence(t(item.metadata["text"])) for item in OPTIONS}
        for name in IN_SIGHT:
            self._setting(block.body, name, texts[name]).pack(fill="x")
        fold = ttk.Frame(block.body)
        fold.pack(fill="x", pady=px(8, 0))
        self.more_button = ttk.Button(fold, compound="left", style="Link.TButton", command=self._fold_settings, cursor="hand2")
        self.more_button.pack(side="left")
        self.more_text = tk.StringVar()
        ttk.Label(fold, textvariable=self.more_text, style="Muted.TLabel").pack(side="left", padx=px(12, 0))
        self.usual_button = ttk.Button(fold, text=t("Usual settings"), style="Small.TButton", command=self.usual_settings)
        self.more = ttk.Frame(block.body)
        halves = [ttk.Frame(self.more), ttk.Frame(self.more)]
        for column, half in enumerate(halves):
            half.grid(row=0, column=column, sticky="new", padx=px(0, 28) if column == 0 else 0)
            self.more.columnconfigure(column, weight=1, uniform="half")
        half = halves[0]
        for item in OPTIONS:
            if item.metadata["part"]:
                half = halves[item.metadata["part"] in ("Names and what is left out", "Comparing the samples")]
                ttk.Label(half, text=t(item.metadata["part"]), style="Strong.TLabel").pack(anchor="w", pady=px(12, 3))
            if item.name not in IN_SIGHT:
                self._setting(half, item.name, texts[item.name]).pack(fill="x", pady=1)
        self._show_fold(self._unfolded)
        saving = widgets.Block(page, t("Save results to"), help=t(
            "Each analysis gets a folder of its own, <name>_<date-time>: report.html, the tables, and run.json with every version, "
            "setting and SHA-256."))
        saving.pack(fill="x", pady=px(0, widgets.GAP))
        saving.tool(t("Open folder"), lambda: self.open_folder(self.out_folder))
        widgets.Words(saving.body, text=windows_path(self.out_folder)).pack(fill="x")

    def _setting(self, parent: ttk.Frame, name: str, text: str) -> ttk.Frame:
        """A line of the settings: a tick or a number, and what it is; a changed one also says what is usual."""
        line, variable = ttk.Frame(parent), self.options[name]
        line.columnconfigure(1, weight=1)
        words = widgets.Words(line, text=text)
        if isinstance(variable, tk.BooleanVar):
            ttk.Checkbutton(line, variable=variable).grid(row=0, column=0, sticky="nw")
            words.bind("<Button-1>", lambda _: variable.set(not variable.get()))
        else:
            ttk.Entry(line, textvariable=variable, width=7).grid(row=0, column=0, sticky="nw", padx=px(0, 10))
        words.grid(row=0, column=1, sticky="ew", pady=px(2, 0))
        words.said, self.setting_words[name] = text, words
        return line

    def _references_page(self, page: ttk.Frame) -> None:
        block = widgets.Block(page, t("Reference databases"), padding=0)
        block.pack(fill="both", expand=True, pady=px(0, widgets.GAP))
        self.idle_controls.append(block.tool(t("Prepare reference…"), self.reference_dialog))
        block.tool(t("Refresh"), self.refresh_references)
        self.reference_about = tk.StringVar()
        widgets.foot(block.body, self.reference_about)
        frame, self.reference_tree = widgets.table(block.body, (
            ("name", t("Name"), 170, "w", True), ("version", t("Version"), 80, "w", True), ("id", t("Short name"), 160, "w", True),
            ("cut", t("Cut for the primers"), 160, "w", True), ("sequences", t("Sequences"), 70, "e", False),
            ("licence", t("Licence"), 110, "w", True), ("size", t("Size"), 60, "e", False)), height=10, edge=False, selectmode="browse",
            spare={"licence": 110, "id": 160})
        frame.pack(fill="both", expand=True)
        self.references_empty = widgets.Empty(self.reference_tree, t(
            "No reference is prepared yet. Press “Prepare reference…”: it tells which file to download."))
        self.reference_tree.bind("<<TreeviewSelect>>", lambda _: self._choose_reference(self._row(self.reference_tree)))

    def _finished_page(self, page: ttk.Frame) -> None:
        block = widgets.Block(page, t("Finished analyses"), padding=0)
        block.pack(fill="both", expand=True, pady=px(0, widgets.GAP))
        block.tool(t("Open folder"), self.open_out)
        self.report_button = block.tool(t("Open report"), self.open_report)
        self.report_button.configure(style="Head.Accent.TButton")
        self.finished_about = tk.StringVar()
        widgets.foot(block.body, self.finished_about)
        frame, self.finished_tree = widgets.table(block.body, (
            ("name", t("Name"), 220, "w", True), ("when", t("Date"), 114, "w", False), ("samples", t("Samples"), 70, "e", False),
            ("reads", t("Reads"), 90, "e", False), ("kept", t("Kept"), 90, "e", False), ("asvs", t("ASVs"), 60, "e", False)),
            height=10, edge=False, selectmode="browse")
        frame.pack(fill="both", expand=True)
        self.finished_empty = widgets.Empty(self.finished_tree, t("No finished analyses yet."))
        self.finished_tree.bind("<<TreeviewSelect>>", lambda _: self._describe_finished())
        self.finished_tree.bind("<Double-1>", lambda event: self.finished_tree.identify_row(event.y) and self.open_report())
        self.finished_tree.bind("<Return>", lambda _: self.open_report())

    # ---------------------------------------------------------------- what stays for the next start
    def _save(self) -> None:
        kept = {"pair": self.pair_key.get(), "own": {key: variable.get() for key, variable in self.own.items()},
                "reference": self.reference_id.get(), "name": self.job_name.get(), "threads": self.threads.get(),
                "settings": {item.name: self.options[item.name].get() for item in OPTIONS if self._changed(item)},
                "samples": [{"label": sample.label, "files": list(sample.given), "group": sample.group, "run": sample.run,
                             "control": sample.control} for sample in self.samples]}
        from metapool.runtime.store import atomic_json
        try:
            self._memory.parent.mkdir(parents=True, exist_ok=True)
            atomic_json(self._memory, kept)
        except OSError:
            pass    # a drive that is not there: the window works without it

    def _restore(self) -> None:
        """What a file does not say, or says wrong, is as in a new window."""
        try:
            kept = json.loads(self._memory.read_text(encoding="utf-8"))
            samples = [Sample(str(one["label"]), tuple(on_this_computer(file) for file in one["files"]), str(one["group"]), str(one["run"]),
                              one["control"] is True) for one in kept["samples"] if one["files"]]
            words = [(self.reference_id, kept["reference"]), (self.job_name, kept["name"]), (self.threads, kept["threads"]),
                     *((variable, kept["own"][key]) for key, variable in self.own.items())]
            settings = {name: value for name, value in kept["settings"].items()
                        if name in self.options and isinstance(value, bool) == isinstance(self.options[name], tk.BooleanVar)}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return
        self.samples = samples
        for variable, value in words:
            variable.set(str(value))
        for name, value in settings.items():
            self.options[name].set(value)
        if kept.get("pair") in (*primers.PAIRS, primers.CUSTOM):
            self.pair_key.set(kept["pair"])

    # ---------------------------------------------------------------- primers and references
    def _pair(self) -> primers.Pair:
        """The chosen pair; raises when the user's own is not whole."""
        if self.pair_key.get() != primers.CUSTOM:
            return primers.pair(self.pair_key.get())
        own = {key: variable.get().strip() for key, variable in self.own.items()}
        if not all(own.values()):
            raise GenusError("Primers of your own need both sequences and the shortest and the longest length between them")
        between = [whole(Text("Letters between the primers"), own[key], 50, 2000) for key in ("shortest", "longest")]
        return primers.pair(primers.CUSTOM, own["forward"], own["reverse"], *between)

    def _pair_options(self) -> list[str]:
        pair = self._pair()
        return ["--pair", pair.key, *(["--forward", pair.forward, "--reverse", pair.reverse, "--shortest", str(pair.shortest),
                                       "--longest", str(pair.longest)] if pair.key == primers.CUSTOM else [])]

    def _choose_pair(self) -> None:
        self.pair_key.set(list(pair_names())[self.pair_box.current()])
        with smooth.held(self.tabs):        # the fields for primers of the user's own come or go
            self._forget()
            self._describe()

    def _own_typed(self, *_) -> None:
        if self.seen or any(self.said):
            self._forget()
        self._describe()

    @staticmethod
    def _row(tree: ttk.Treeview) -> int:
        return int(next(iter(tree.selection()), -1))

    def _choose_reference(self, place: int) -> None:
        """The reference of the next analysis, chosen on either page."""
        if 0 <= place < len(self.references):
            self.reference_id.set(self.references[place]["id"])
            self.reference_box.current(place)
            if self._row(self.reference_tree) != place:
                self.reference_tree.selection_set(str(place))
        self._describe()

    def _reference(self) -> dict | None:
        return next((one for one in self.references if one["id"] == self.reference_id.get()), None)

    def _describe(self) -> None:
        """What the chosen primers are, and what the chosen reference has for them."""
        if self.pair_key.get() == primers.CUSTOM:
            self.own_row.grid(row=4, column=0, columnspan=2, sticky="ew", pady=px(12, 0))
        else:
            self.own_row.grid_forget()
        chosen, pair, letters = self._reference(), None, i18n.language()
        try:
            pair = self._pair()
            self.pair_text.set(t("Forward {forward}, reverse {reverse}; {shortest} to {longest} letters between them", forward=pair.forward,
                                 reverse=pair.reverse, shortest=pair.shortest, longest=pair.longest))
        except GenusError as error:
            self.pair_text.set(error.shown(letters))
        self.cut_button.grid_forget()
        warn, about = False, ""
        if chosen is None:
            text = t("No reference is prepared yet. Press “Prepare reference…”: it tells which file to download.")
        else:
            used = reference.used(chosen, pair) if pair else reference.WHOLE
            entry, name = chosen["files"][used], f"{chosen['name']} {chosen['version']}"
            text = t("{name}: {count} sequences between these primers. Licence: {licence}", name=name, licence=chosen["licence"],
                     count=number(entry["sequences"], 0, letters))
            if used == reference.WHOLE:
                warn = True
                text = t("{name} is not cut for these primers yet. Without that the whole genes are compared: slower, with more memory.", name=name)
                if pair:
                    self.cut_button.grid(row=3, column=1, sticky="w", padx=px(28, 0), pady=px(8, 0))
            about = "\n".join(filter(None, (chosen["source"], chosen.get("citation"))))
        self.reference_text.set(text)
        self.reference_words.configure(style="Warning.TLabel" if warn else "Muted.TLabel")
        self.reference_about.set(about or t("The reference is prepared once, for the primers you use."))

    def refresh_references(self) -> None:
        if self.linux is not None:
            self._ask("references", "references", "--json")

    def _show_references(self, found: list[dict]) -> None:
        self.references = found
        self.reference_box["values"] = [f"{one['name']} {one['version']} ({one['id']})" for one in found]
        self.reference_box.set("")
        self.reference_tree.delete(*self.reference_tree.get_children())
        for place, one in enumerate(found):
            files = one["files"]
            self.reference_tree.insert("", "end", iid=str(place), values=(
                one["name"], one["version"], one["id"], ", ".join(name for name in files if name != reference.WHOLE),
                number(files[reference.WHOLE]["sequences"], 0, i18n.language()), one["licence"],
                size_text(sum(entry["size_bytes"] for entry in files.values()))))
        theme.stripe(self.reference_tree)
        self.references_empty.see()
        ids = [one["id"] for one in found]
        self._choose_reference(ids.index(self.reference_id.get()) if self.reference_id.get() in ids else 0 if ids else -1)

    def reference_dialog(self) -> None:
        if self.linux is not None and self.process is None and (self._dialog is None or not self._dialog.window.winfo_exists()):
            self._dialog = ReferenceDialog(self)

    def cut_reference(self) -> None:
        try:
            arguments = ["cut-reference", "--reference", self.reference_id.get(), *self._pair_options(), "--threads", self._threads()]
        except GenusError as error:
            self._refuse(error.shown(i18n.language()))
            return
        self._command(arguments, t("Cutting the reference for these primers…"), kind="reference")

    # ---------------------------------------------------------------- samples
    def _cells(self, place: int) -> tuple:
        sample, seen = self.samples[place], self.seen.get(place, {})
        return (sample.label, sample.group, sample.run, t("yes") if sample.control else "",
                i18n.percent(100 * seen["primers"]) if "primers" in seen else "",
                " / ".join(map(str, seen.get("lengths", ()))), ", ".join(path.name for path in sample.files))

    def _show_samples(self) -> None:
        chosen = [item for item in self.sample_tree.selection() if int(item) < len(self.samples)]
        self.sample_tree.delete(*self.sample_tree.get_children())
        for place in range(len(self.samples)):
            self.sample_tree.insert("", "end", iid=str(place), values=self._cells(place))
        theme.stripe(self.sample_tree)
        self.sample_tree.configure(height=min(10, max(5, len(self.samples))))       # more than ten scroll
        self.samples_empty.see()
        self.sample_tree.selection_set(chosen)
        self._show_count()
        self._load_marks()

    def _show_count(self) -> None:
        groups = Counter(sample.group for sample in self.samples if not sample.control)
        controls = sum(sample.control for sample in self.samples)
        said = [t("Samples: {count}", count=len(self.samples) - controls), t("negative controls: {count}", count=controls)]
        if set(groups) - {""}:
            said.append(t("groups: {groups}", groups=", ".join(f"{name or t('No group')} {count}" for name, count in sorted(groups.items()))))
        self.count_text.set("; ".join(said) if self.samples else "")
        self._count_line.grid() if self.samples else self._count_line.grid_remove()
        for key in ("group", "run"):
            self.mark_boxes[key]["values"] = sorted({getattr(sample, key) for sample in self.samples} - {""})

    def _files_of(self, event) -> str:
        """The full paths of the sample under the mouse: the table shows the names only."""
        row = self.sample_tree.identify_row(event.y) if event is not None else ""
        return "\n".join(self.samples[int(row)].given) if row else ""

    def _chosen(self) -> list[int]:
        return [int(item) for item in self.sample_tree.selection()]

    def _select_all(self, event) -> str | None:
        """Ctrl+A by the key itself: with a Russian keyboard its letter is another."""
        if event.keysym.lower() in ("a", "cyrillic_ef") or os.name == "nt" and event.keycode == 65:
            self.sample_tree.selection_set(self.sample_tree.get_children())
            return "break"
        return None

    def _load_marks(self) -> None:
        """The fields below the table show what the chosen rows have in common."""
        chosen = [self.samples[index] for index in self._chosen()]
        self._loading = True
        for key in ("group", "run"):
            values = {getattr(sample, key) for sample in chosen}
            self.marks[key].set(values.pop() if len(values) == 1 else "")
        self.marks["label"].set(chosen[0].label if len(chosen) == 1 else "")
        self.marks["control"].set(bool(chosen) and all(sample.control for sample in chosen))
        self._loading = False
        for key, box in self.mark_boxes.items():
            box.state(["!disabled" if len(chosen) == 1 or chosen and key != "label" else "disabled"])

    def _mark(self, key: str) -> None:
        """What is typed below the table goes to the chosen rows at once."""
        if self._loading:
            return
        value = self.marks[key].get()
        for place in self._chosen():
            setattr(self.samples[place], key, value)
            self.sample_tree.item(str(place), values=self._cells(place))
        self._show_count()

    def _add(self, found: list[Sample], *, again: bool = False) -> int:
        """Adds samples and returns how many. One whose files are in the list already stays as it is; with `again` it makes
        room for those of a table, which says more: each of them stands where the first with a file of its own stood."""
        from metapool.gui.samples import unique_labels
        kinds = {len(sample.files) for sample in [*self.samples, *found]}
        if len(kinds) > 1:
            self._refuse(t("Samples with two files of reads and samples with one cannot be analysed together"))
            return 0
        places = {path: place for place, sample in enumerate(self.samples) for path in sample.files}
        taken = [min((places[path] for path in sample.files if path in places), default=None) for sample in found]
        files = {path for sample in found for path in sample.files} if again else set()
        rows = [[sample] if files.isdisjoint(sample.files) else [] for sample in self.samples]
        for sample, place in zip(found, taken):
            if place is None:
                rows.append([sample])
            elif again:
                rows[place].append(sample)
        before, self.samples = len(self.samples), [sample for row in rows for sample in row]
        added = max(0, len(self.samples) - before)
        for sample, label in zip(self.samples, unique_labels([sample.label for sample in self.samples])):
            sample.label = label
        self._forget()
        return added

    def _add_paths(self, paths: list[Path]) -> None:
        from metapool.gui.samples import pair_by_common_name
        pairs, singles, labels = pair_by_common_name([path for path in paths if FASTQ.search(path.name)])
        if not pairs and len(singles) == 2:
            for (first, name), (second, _) in (singles, singles[::-1]):     # the names do not say which is R1
                if messagebox.askyesno(NAME, t("Are these two files the two reads of one sample?\n\n{files}",
                                               files=f"R1: {first.name}\nR2: {second.name}"), parent=self.root):
                    pairs, labels, singles = [(first, second)], [name], []
                    break
        found = ([Sample(sample_table.label(label), pair) for pair, label in zip(pairs, labels)] if pairs else
                 [Sample(sample_table.label(label), (path,)) for path, label in singles])
        if not found:
            self._refuse(t("There are no FASTQ files (.fastq, .fq, .gz or not)."))
            return
        said = [t("Samples added: {count}.", count=self._add(found))]
        if pairs and singles:
            said.append(t("Left out, for there is no second file: {files}", files=", ".join(path.name for path, _ in singles[:5])
                          + ("…" if len(singles) > 5 else "")))
        self.say(" ".join(said))

    def add_files(self) -> None:
        paths = filedialog.askopenfilenames(parent=self.root, title=t("Files of one or more samples, R1 and R2"),
                                            filetypes=[("FASTQ", "*.fastq *.fq *.fastq.gz *.fq.gz"), (t("All files"), "*.*")])
        if paths:
            self._add_paths([Path(path) for path in paths])

    def add_folder(self) -> None:
        from metapool.gui.samples import read_files
        folder = filedialog.askdirectory(parent=self.root, title=t("Folder with the samples' reads"))
        if folder:
            self._add_paths(read_files(folder))

    def add_table(self) -> None:
        path = filedialog.askopenfilename(parent=self.root, title=t("Table of samples"),
                                          filetypes=[(t("Table"), "*.tsv *.csv *.txt"), (t("All files"), "*.*")])
        if not path:
            return
        try:
            if "reads1" in sample_table.lines(Path(path))[0]:
                said = t("Samples added: {count}.", count=self._add(sample_table.read(Path(path), on_this_computer), again=True))
            else:
                self.samples, named = sample_table.marked(Path(path), self.samples)
                said = t("The table has groups for {count} of {total} samples.", count=named, total=len(self.samples))
                self._show_samples()
        except GenusError as error:
            self._refuse(error.shown(i18n.language()))
            return
        self.say(said)

    def remove_samples(self) -> None:
        chosen = set(self._chosen())
        self.samples = [sample for index, sample in enumerate(self.samples) if index not in chosen]
        self.sample_tree.selection_set(())
        self._forget()

    def clear_samples(self) -> None:
        self.samples = []
        self._forget()

    def _forget(self) -> None:
        """What a check said is of the samples and the primers it was asked about."""
        self.seen, self.said = {}, ([], [])
        self._turn += 1
        self._show_samples()
        self._show_notes()

    def _show_notes(self) -> None:
        for line in self.notes.winfo_children():
            line.destroy()
        problems, warnings = self.said
        for text, style in (*(("⚠ " + text, "Warning.TLabel") for text in problems), *((text, "Muted.TLabel") for text in warnings)):
            widgets.Words(self.notes, text=text, style=style).pack(fill="x", pady=px(5, 0))
        if problems or warnings:
            self.notes.grid(row=2, column=0, sticky="ew", pady=px(4, 0))
        else:
            self.notes.grid_forget()

    # ---------------------------------------------------------------- settings
    def _value(self, item):
        raw = self.options[item.name].get()
        if isinstance(item.default, bool):
            return raw
        try:
            return type(item.default)("".join(raw.split()).replace(",", "."))
        except ValueError:
            raise out_of_range(Text(item.metadata["text"]), item.metadata["low"], item.metadata["high"], raw.strip() or "–") from None

    def _changed(self, item) -> bool:
        try:
            return self._value(item) != item.default
        except GenusError:
            return True

    def _show_changed(self, *_) -> None:
        count = 0
        for item in OPTIONS:
            words, changed = self.setting_words[item.name], self._changed(item)
            usual = item.default if isinstance(item.default, bool) else number(item.default, int(isinstance(item.default, float)), i18n.language())
            if not isinstance(item.default, bool):
                words.configure(text=words.said + (" (" + t("usual: {value}", value=usual) + ")" if changed else ""))
            count += changed
        self.more_text.set(t("changed: {count}", count=count) if count else t("all as usual"))
        if count:
            self.usual_button.pack(side="left", padx=px(12, 0))
        else:
            self.usual_button.pack_forget()

    def usual_settings(self) -> None:
        for item in OPTIONS:
            self.options[item.name].set(item.default)

    def _show_fold(self, unfold: bool) -> None:
        self._unfolded = unfold
        self.more_button.configure(text=" " + (t("Fewer settings") if unfold else t("More settings")),
                                   image=theme.icon(self.root, "up" if unfold else "down", "soft_text", 14))
        if unfold:
            self.more.pack(fill="x")
        else:
            self.more.pack_forget()

    def _fold_settings(self) -> None:
        with smooth.held(self.tabs):
            self._show_fold(not self._unfolded)

    def _threads(self) -> str:
        return str(whole(Text("CPU threads"), self.threads.get(), 1, 256))

    # ---------------------------------------------------------------- running
    def _refuse(self, message: str) -> None:
        messagebox.showinfo(NAME, message, parent=self.root)

    def _command(self, arguments: list[str], message: str, *, kind: str) -> None:
        self._answer = {}
        self._run(["--language", i18n.language(), *arguments], message, kind=kind)

    def start(self, command: str) -> None:
        """«Check the reads» or the whole analysis, which looks at the reads first too."""
        missing = [text for wrong, text in ((self.linux is None, t("No MetaPool Linux runtime.")),
                                            (self._reference() is None, t("Choose a reference, or prepare one.")),
                                            (not self.samples, t("Add samples."))) if wrong]
        if missing:
            self._refuse("\n".join(missing))
            return
        for sample in self.samples:
            for key in ("label", "group", "run"):
                setattr(sample, key, " ".join(getattr(sample, key).split()))
        try:
            settings = Settings(self._pair(), **{item.name: self._value(item) for item in OPTIONS})
            sample_table.checked(self.samples)
            arguments = [command, "--reference", self.reference_id.get(), *self._pair_options(), "--threads", self._threads(), *settings.options()]
        except GenusError as error:
            self._refuse(error.shown(i18n.language()))
            return
        self._save()
        table = self.project_root / "work" / f".metagenus-samples-{uuid.uuid4().hex}.tsv"        # another window may begin in the same second
        try:
            self.out_folder.mkdir(parents=True, exist_ok=True)
            table.parent.mkdir(parents=True, exist_ok=True)
            sample_table.write(table, self.samples)
        except OSError as error:
            self.say(t("Not done: {reason}", reason=error), failed=True)
            return
        self._table = table
        arguments += ["--samples", linux_form(table)]
        if command == "run":
            arguments += ["--out", linux_form(self.out_folder), "--name=" + self.job_name.get().strip()]
        self._forget()
        self._asked = self._turn
        self._command(arguments, t("Looking at the reads…"), kind=command)

    def _progress(self, event: dict) -> None:
        if event["event"] == "step":
            self.say(event["text"])
            self.share(event.get("share"))
        elif event["event"] == "findings" and self._asked == self._turn:
            places = {sample.label: place for place, sample in enumerate(self.samples)}
            self.seen, self.said = {places[one["label"]]: one for one in event["samples"] if one["label"] in places}, (event["problems"], event["warnings"])
            self._show_samples()
            self._show_notes()
        elif event["event"] == "done":
            self._answer = event

    def _received(self, kind: str, value) -> None:
        if kind == "references":
            self._show_references(value)
        elif kind == "analyses":
            self.finished = value
            self._show_finished()
        elif kind == "suggested" and self._dialog is not None:
            self._dialog.suggested(*value)

    def _drop_table(self) -> None:
        if self._table is not None:
            self._table.unlink(missing_ok=True)
            self._table = None

    def _done(self, kind: str, code: int, reason: str) -> None:
        self._drop_table()
        if kind == "check" and self._asked != self._turn and not self._stopping:
            self.say(t("The list or the primers were changed while the reads were looked at: check the reads again."), failed=True)
        elif kind == "check" and (code == 0 or self.said[0]):
            self.say(t("The analysis cannot begin like this: see ⚠ under the samples.") if self.said[0] else
                     t("The primers are where they should be; the analysis can begin."), failed=bool(self.said[0]))
        elif code:
            self.not_done(reason)
        else:
            self.say(self._answer.get("text", ""))
            if kind == "reference":
                made = self._answer["reference"]
                self.reference_id.set(made["id"])
                self._show_references(sorted([*(one for one in self.references if one["id"] != made["id"]), made], key=lambda one: one["id"]))
            else:
                self.refresh_finished(PurePosixPath(self._answer.get("folder", "")).name)
                self.tabs.select(2)

    def close(self) -> None:
        self._save()
        super().close()
        if self._closed:
            self._drop_table()

    # ---------------------------------------------------------------- finished analyses
    def refresh_finished(self, chosen: str = "") -> None:
        self._newest = chosen
        self._later("analyses", lambda: finished_analyses(self.out_folder))

    def _show_finished(self) -> None:
        tree, letters = self.finished_tree, i18n.language()
        chosen = self._newest or next(iter(tree.selection()), "")
        tree.delete(*tree.get_children())
        for one in self.finished:
            tree.insert("", "end", iid=one["folder"].name, values=(
                one["name"], f"{one['when']:%Y-%m-%d %H:%M}", one["samples"], number(one["reads"], 0, letters),
                i18n.percent(100 * one["kept"] / one["reads"]) if one["reads"] else "", number(one["asvs"], 0, letters)))
        theme.stripe(tree)
        self.finished_empty.see()
        if self.finished:
            row = chosen if chosen and tree.exists(chosen) else self.finished[0]["folder"].name     # "" is the root: it always exists
            tree.selection_set(row)
            tree.see(row)
        self._newest = ""
        self.report_button.state(["!disabled" if self.finished else "disabled"])
        self._describe_finished()

    def _describe_finished(self) -> None:
        """How the chosen analysis was made."""
        folder = self._finished_folder()
        one = next((one for one in self.finished if one["folder"] == folder), None)
        if one is None:
            self.finished_about.set(t("Each analysis has a report, tables and a record of how it was made."))
            return
        pair = one["pair"]
        self.finished_about.set(t("Primers: {primers}. Reference: {reference}. Settings: {settings}.", reference=one["reference"],
                                  primers=f"{pair['forward']} / {pair['reverse']}" if pair["key"] == primers.CUSTOM else f"{pair['region']}, {pair['names']}",
                                  settings=t("changed: {count}", count=one["changed"]) if one["changed"] else t("all as usual")))

    def _finished_folder(self) -> Path | None:
        row = next(iter(self.finished_tree.selection()), None)
        return self.out_folder / row if row else None

    def open_report(self) -> None:
        folder = self._finished_folder()
        if folder is not None:
            self._show(folder / "report.html")

    def open_out(self) -> None:
        self._show(self._finished_folder() or self.out_folder)

    def _show(self, path: Path) -> None:
        if not path.exists() and path != self.out_folder:
            self.refresh_finished()     # deleted beside the window
            return
        try:
            self.out_folder.mkdir(parents=True, exist_ok=True)
            program.show_file(path)
        except OSError as error:
            self.say(str(error), failed=True)


class ReferenceDialog:
    """«Prepare reference…»: which file to download, what the file is, for which primers it is cut."""

    ABOUT = ("name", "version", "source", "licence", "citation")

    def __init__(self, app: GenusApp):
        self.app = app
        window = self.window = smooth.dialog(app.root, t("Prepare a reference"), grab=True)     # its primers are the window's
        frame = ttk.Frame(window, padding=px(18))
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)
        widgets.Words(frame, first=700, text=t(
            "MetaGenus downloads nothing by itself. For bacteria the usual database is SILVA: take the newest file "
            "SILVA_…_SSURef_NR99_tax_silva_trunc.fasta.gz from its site (about 300 MB, free) and choose it here. "
            "GTDB and Greengenes2 are read too.")).grid(row=0, column=0, columnspan=3, sticky="ew")
        ttk.Button(frame, text=t("Open SILVA's site"), command=lambda: webbrowser.open(SILVA)).grid(row=1, column=0, columnspan=3, sticky="w", pady=px(6, 10))
        self.fields = {key: tk.StringVar(window) for key in ("fasta", "table", *self.ABOUT, "id", "fields")}
        for key in ("fasta", "table"):      # what was typed of the headers of one file is not of another; its field may be out of sight
            self.fields[key].trace_add("write", lambda *_: self.fields["fields"].set(""))
        rows = (("fasta", t("File of the database (FASTA)")), ("table", t("Table of names, if it is a file of its own")), ("name", t("Name")),
                ("version", t("Version")), ("source", t("Source (address)")), ("licence", t("Licence")), ("citation", t("Paper to cite")),
                ("id", t("Short name (Latin letters, digits, . _ -)")), ("fields", t("What the fields of a header are")))
        self.lines: dict[str, tuple] = {}
        for row, (key, text) in enumerate(rows, 2):
            line = [ttk.Label(frame, text=text), ttk.Entry(frame, textvariable=self.fields[key], width=62)]
            line[0].grid(row=row, column=0, sticky="w", pady=px(4))
            line[1].grid(row=row, column=1, sticky="ew", padx=px(10, 0), pady=px(4))
            if key in ("fasta", "table"):
                ttk.Button(frame, text=t("Browse…"), command=lambda key=key, text=text: self.browse(key, text)).grid(row=row, column=2, padx=px(8, 0))
            self.lines[key] = tuple(line)
        for part in self.lines["fields"]:
            part.grid_remove()      # until a file is of an unknown form
        self.said = tk.StringVar(window)
        self.words = widgets.Words(frame, textvariable=self.said, style="Muted.TLabel", first=700)
        self.words.grid(row=11, column=0, columnspan=3, sticky="ew", pady=px(6, 0))
        ttk.Label(frame, text=t("Cut it for the primers")).grid(row=12, column=0, sticky="w", pady=px(10, 0))
        ticks = widgets.Flow(frame, gap=16)
        ticks.grid(row=12, column=1, columnspan=2, sticky="ew", padx=px(10, 0), pady=px(10, 0))
        chosen = app.pair_key.get()
        self.pairs: dict[str, tk.BooleanVar] = {}
        for pair in primers.PAIRS.values():
            if pair.region == pair.key:     # one of the pairs of a region: they are cut alike
                mine = chosen in primers.PAIRS and primers.PAIRS[chosen].region == pair.region
                self.pairs[pair.key] = tk.BooleanVar(window, mine)
                ticks.add(ttk.Checkbutton(ticks, text=pair.region, variable=self.pairs[pair.key]))
        if chosen == primers.CUSTOM:
            self.pairs[chosen] = tk.BooleanVar(window, True)
            ticks.add(ttk.Checkbutton(ticks, text=t("Primers of your own"), variable=self.pairs[chosen]))
        buttons = ttk.Frame(frame)
        buttons.grid(row=13, column=0, columnspan=3, sticky="e", pady=px(14, 0))
        ttk.Button(buttons, text=t("Close"), command=window.destroy).pack(side="left")
        ttk.Button(buttons, text=t("Prepare"), style="Accent.TButton", command=self.prepare).pack(side="left", padx=px(8, 0))

    def browse(self, key: str, title: str) -> None:
        kinds = [("FASTA", "*.fasta *.fasta.gz *.fa *.fa.gz *.fna *.fna.gz")] if key == "fasta" else [(t("Table"), "*.tsv *.tsv.gz *.txt *.txt.gz")]
        path = filedialog.askopenfilename(parent=self.window, title=title, filetypes=[*kinds, (t("All files"), "*.*")])
        if path:
            self.fields[key].set(windows_path(Path(path)))
            self.look()

    def _files(self) -> list[str]:
        found = []
        for key in ("fasta", "table"):
            path = self.fields[key].get().strip()
            found += [f"--{key}", linux_form(Path(path))] if path else []
        return found

    def look(self) -> None:
        """Asks Linux what the file is."""
        if self.fields["fasta"].get().strip():
            self._say(t("Reading the headers…"))
            asked, linux, language = self._files(), self.app.linux, i18n.language()
            self.app._later("suggested", lambda: self._asked(linux, language, asked))

    @staticmethod
    def _asked(linux, language: str, asked: list[str]) -> tuple[list[str], dict]:
        try:
            return asked, linux.run_json("--language", language, "suggest", *asked)
        except RuntimeError as error:
            return asked, {"form": "", "problem": str(error).splitlines()[-1].removeprefix(NAME + ": "), "headers": []}

    def suggested(self, asked: list[str], found: dict) -> None:
        if not self.window.winfo_exists() or asked != self._files():
            return      # another file was chosen meanwhile
        for key in (*self.ABOUT, "id"):
            if found.get(key):
                self.fields[key].set(found[key])
        unknown = bool(found["headers"]) and not found["form"]
        for part in self.lines["fields"]:
            part.grid() if unknown else part.grid_remove()
        if found["form"]:
            self._say(t("Recognised: {form}. The first header: {header}", form=found["form"], header=found["headers"][0][:160]))
        else:
            self._say(found["problem"] + ("\n" + t("A letter for every field between the semicolons, in their order: d domain, k kingdom, p phylum, "
                                                   "c class, o order, f family, g genus, s species, - a field that is none of these.") if unknown else ""),
                      warn=True)

    def _say(self, text: str, *, warn: bool = False) -> None:
        self.said.set(text)
        self.words.configure(style="Warning.TLabel" if warn else "Muted.TLabel")

    def prepare(self) -> None:
        values = {key: variable.get().strip() for key, variable in self.fields.items()}
        if not all(values[key] for key in ("fasta", "name", "version", "source", "licence", "id")):
            self._say(t("Fill in every field."), warn=True)
            return
        if self.app.process is not None:        # started in the main window while this dialog was open
            self._say(t("A job is running"), warn=True)
            return
        arguments = ["prepare-reference", *self._files(), *(f"--{key}={values[key]}" for key in (*self.ABOUT, "id", "fields") if values[key])]
        try:
            for key, ticked in self.pairs.items():
                if ticked.get():
                    arguments += self.app._pair_options() if key == primers.CUSTOM else ["--pair", key]
            arguments += ["--threads", self.app._threads()]
        except GenusError as error:
            self._say(error.shown(i18n.language()), warn=True)
            return
        self.window.destroy()
        self.app._command(arguments, t("Preparing the reference…"), kind="reference")


def main(project_root: str | Path) -> int:
    return program.open_window(GenusApp, project_root)
