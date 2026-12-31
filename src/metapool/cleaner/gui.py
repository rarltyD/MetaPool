"""The MetaCleaner window: host read removal before MetaPool.

Its own window and icon beside MetaPool, in the frame that the three programs share (gui/shell.py): a new cleaning, the
host databases, the cleaned samples. What it has in common with MetaGenus's window is in gui/program.py. Every cleaning
goes to one folder, <MetaPool folder>/MetaCleaner-results, one folder per sample. «Stop» closes the command's
input: it stops Bowtie2; the sample being cleaned is not published.
"""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import subprocess
import uuid
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from metapool.cleaner import NAME, provenance, results_folder
from metapool.gui import i18n, program, smooth, theme, widgets
from metapool.gui.debug_window import size_text
from metapool.gui.i18n import t
from metapool.gui.program import linux_form, start_language, windows_path  # noqa: F401 (start_language: for the tests)
from metapool.gui.theme import px

SCRIPT = program.script("cleaner")


class Linux(program.Linux):
    package = "cleaner"


class CleanerApp(program.ProgramWindow):
    name, system = NAME, Linux

    def __init__(self, root: tk.Tk, project_root: str | Path, *, language: str | None = None, linux=None):
        self.hosts: list[dict] = []
        self.samples: list[tuple[str, str, str | None]] = []
        self.cleaned: list[dict] = []           # what lies in the folder of results, the newest first
        self.out_folder = results_folder(project_root)
        # made once: a change of the language builds the window again around them
        self.host_id = ""
        self.threads = tk.StringVar(root, str(max(1, (os.cpu_count() or 2) - 1)))
        self.keep_host = tk.BooleanVar(root, False)
        super().__init__(root, project_root, language=language, linux=linux)
        if self.linux is not None:
            self.refresh_hosts()
        self.refresh_cleaned()

    # ---------------------------------------------------------------- layout
    def _title(self) -> str:
        return t("MetaCleaner — host read removal")

    def _first_words(self) -> str:
        return t("Choose a host and samples.")

    def _sections(self) -> None:
        self.start_button = ttk.Button(self.shell.actions, text=t("Start cleaning"), command=self.start_cleaning, style="Side.Accent.TButton")
        self.first_buttons = (self.start_button,)
        page = self._page(t("New cleaning"), "new")
        self._host_block(page)
        self._samples_block(page)
        self._settings_block(page)
        self._hosts_page(self._page(t("Host databases"), "database", scrolls=False))
        self._cleaned_page(self._page(t("Results"), "results", scrolls=False))
        self._show_hosts(self.hosts)
        self._show_samples()
        self._show_cleaned()

    def _host_block(self, page: ttk.Frame) -> None:
        block = widgets.Block(page, t("Host"), help=t("A host database is built from the FASTA of its genome assembly "
                                                      "(e.g. honey bee — GCF_003254395.2)."))
        block.pack(fill="x", pady=px(0, widgets.GAP))
        self.idle_controls.append(block.tool(t("Prepare host database…"), self.host_dialog))
        self.host_box = ttk.Combobox(block.body, state="readonly")
        self.host_box.pack(fill="x")
        self.host_box.bind("<<ComboboxSelected>>", lambda _: self._choose_host(self.host_box.current()))
        self.host_text = tk.StringVar()
        widgets.Words(block.body, textvariable=self.host_text, style="Muted.TLabel").pack(fill="x", pady=px(7, 0))

    def _samples_block(self, page: ttk.Frame) -> None:
        block = widgets.Block(page, t("Samples"), padding=0, help=t(
            "A read of the host is known by its whole length, so one with an adapter or a poor tail at its end stays. Trim such reads first: “Trim…” "
            "in MetaPool."))
        block.pack(fill="x", pady=px(0, widgets.GAP))
        for text, command in ((t("Add sample…"), self.add_sample), (t("From folder…"), self.add_folder),
                              (t("Remove"), self.remove_sample), (t("Clear list"), self.clear_samples)):
            block.tool(text, command, gap=18 if command == self.remove_sample else None)
        frame, self.sample_tree = widgets.table(block.body, (
            ("name", t("Name"), 170, "w", True), ("r1", "R1", 300, "w", True), ("r2", "R2", 300, "w", True)), height=4, edge=False,
            about=self._sample_files)
        frame.pack(fill="x")
        self.sample_tree.bind("<Delete>", lambda _: self.remove_sample())
        self.samples_empty = widgets.Empty(self.sample_tree, t(
            "Add a sample or a folder of reads: FASTA or FASTQ (also .gz), single-end or R1+R2 pairs, all of one kind."))
        widgets.rule(block.body)
        self.count_text = tk.StringVar()
        ttk.Label(block.body, textvariable=self.count_text, style="Muted.TLabel", padding=px(14, 7, 14, 8)).pack(anchor="e")

    def _settings_block(self, page: ttk.Frame) -> None:
        block = widgets.Block(page, t("Settings"))
        block.pack(fill="x", pady=px(0, widgets.GAP))
        row = widgets.Flow(block.body, gap=30, line_gap=8)
        row.pack(fill="x")
        widgets.field(row, t("CPU threads"), lambda cell: ttk.Entry(cell, textvariable=self.threads, width=12))
        cell = ttk.Frame(row, padding=px(0, 25, 0, 0))        # on the line of the field beside it
        ttk.Checkbutton(cell, text=t("Also save the host reads (for checking; they take space)"), variable=self.keep_host).pack()
        row.add(cell)
        # one folder for every cleaning, no choice; MetaPool's «From MetaCleaner» reads it.
        saving = widgets.Block(page, t("Save results to"), help=t(
            "Each sample is saved to a folder of its own, <name>_<date-time>: the cleaned "
            "files and cleaning.json (how many reads were removed, SHA-256 of the files, "
            "the host database, the Bowtie2 command). In MetaPool the “From MetaCleaner…” "
            "button adds them."))
        saving.pack(fill="x", pady=px(0, widgets.GAP))
        saving.tool(t("Open folder"), self.open_out)
        widgets.Words(saving.body, text=windows_path(self.out_folder)).pack(fill="x")

    def _hosts_page(self, page: ttk.Frame) -> None:
        block = widgets.Block(page, t("Host databases"), padding=0)
        block.pack(fill="both", expand=True, pady=px(0, widgets.GAP))
        self.idle_controls.append(block.tool(t("Prepare host database…"), self.host_dialog))
        block.tool(t("Refresh"), self.refresh_hosts)
        widgets.foot(block.body, self.host_text)
        frame, self.host_tree = widgets.table(block.body, (
            ("organism", t("Organism"), 160, "w", True), ("accession", t("Assembly"), 135, "w", True), ("id", t("Short name"), 220, "w", True),
            ("kept", t("In the index"), 200, "w", True), ("letters", t("Letters"), 104, "e", False), ("size", t("Size"), 60, "e", False)),
            height=10, edge=False, selectmode="browse")
        frame.pack(fill="both", expand=True)
        self.hosts_empty = widgets.Empty(self.host_tree, t("A host database is built from the FASTA of its genome assembly "
                                                           "(e.g. honey bee — GCF_003254395.2)."))
        self.host_tree.bind("<<TreeviewSelect>>", lambda _: self._choose_host(self._row(self.host_tree)))

    def _cleaned_page(self, page: ttk.Frame) -> None:
        block = widgets.Block(page, t("Cleaned samples"), padding=0)
        block.pack(fill="both", expand=True, pady=px(0, widgets.GAP))
        block.tool(t("Open folder"), self.open_out)
        block.tool(t("Refresh"), self.refresh_cleaned)
        widgets.foot(block.body, t("In MetaPool these samples are added with “From MetaCleaner…”."))
        frame, self.result_tree = widgets.table(block.body, (
            ("name", t("Name"), 160, "w", True), ("kind", t("Type"), 55, "w", False), ("host", t("Host"), 150, "w", True),
            ("records", t("Reads or pairs"), 80, "e", False), ("removed", t("Removed as host"), 80, "e", False),
            ("share", t("Share"), 55, "e", False), ("kept", t("Kept"), 80, "e", False), ("date", t("Date"), 114, "w", False)),
            height=10, edge=False, spare={"kind": 55, "kept": 80, "date": 114})
        frame.pack(fill="both", expand=True)
        self.cleaned_empty = widgets.Empty(self.result_tree, t("Nothing has been cleaned yet."))

    # ---------------------------------------------------------------- hosts
    def refresh_hosts(self) -> None:
        if self.linux is None:
            return
        self._ask("hosts", "hosts", "--json")

    def _received(self, kind: str, value) -> None:
        if kind == "hosts":
            self._show_hosts(value)
        elif kind == "cleaned":
            self.cleaned = value
            self._show_cleaned()
        elif kind == "fasta":
            value()

    def _show_hosts(self, hosts: list[dict]) -> None:
        self.hosts = hosts
        self.host_box["values"] = [f"{one['organism']} ({one['accession']}), {one['id']}" for one in hosts]
        self.host_tree.delete(*self.host_tree.get_children())
        for place, one in enumerate(hosts):
            self.host_tree.insert("", "end", iid=str(place), values=(
                one["organism"], one["accession"], one["id"], i18n.runtime(one["kept"]), i18n.number(one["letters"]),
                size_text(one["index_bytes"]) if "index_bytes" in one else ""))
        theme.stripe(self.host_tree)
        self.hosts_empty.see()
        places = [place for place, one in enumerate(hosts) if one["id"] == self.host_id]
        self._choose_host(places[0] if places else 0 if hosts else -1)

    @staticmethod
    def _row(tree: ttk.Treeview) -> int:
        return int(next(iter(tree.selection()), -1))

    def _choose_host(self, place: int) -> None:
        """The host of the next cleaning, chosen on either page."""
        if 0 <= place < len(self.hosts):
            self.host_id = self.hosts[place]["id"]
            self.host_box.current(place)
            if self._row(self.host_tree) != place:
                self.host_tree.selection_set(str(place))
        self._describe_host()

    def _selected_host(self) -> dict | None:
        return next((one for one in self.hosts if one["id"] == self.host_id), None)

    def _describe_host(self) -> None:
        chosen = self._selected_host()
        if chosen is None:
            self.host_text.set(t("No host databases yet: “Prepare host database…”."))
            return
        text = t("{organism}, {accession}: {letters} letters in the index ({kept}).", organism=chosen["organism"],
                 accession=chosen["accession"], letters=i18n.number(chosen["letters"]), kept=i18n.runtime(chosen["kept"]))
        self.host_text.set(text + "".join("\n⚠ " + i18n.runtime(warning) for warning in chosen.get("warnings", [])))

    def host_dialog(self) -> None:
        if self.linux is None or self.process is not None:
            return
        dialog = smooth.dialog(self.root, t("Prepare host database"))
        frame = ttk.Frame(dialog, padding=px(18))
        frame.pack(fill="both", expand=True)
        fields = {key: tk.StringVar() for key in ("fasta", "organism", "accession", "id")}
        rows = ((t("Genome assembly FASTA"), "fasta"), (t("Organism"), "organism"),
                (t("Assembly (accession.version)"), "accession"), (t("Database ID (Latin letters, digits, . _ -)"), "id"))
        for row, (label, key) in enumerate(rows):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=px(5))
            ttk.Entry(frame, textvariable=fields[key], width=60).grid(row=row, column=1, sticky="ew", padx=px(10), pady=px(5))
        ttk.Button(frame, text=t("Browse…"), command=lambda: fields["fasta"].set(filedialog.askopenfilename(
            parent=dialog, title=t("Genome assembly FASTA"),
            filetypes=[("FASTA", "*.fna *.fa *.fasta *.fna.gz *.fa.gz *.fasta.gz"), (t("All files"), "*.*")])
            or fields["fasta"].get())).grid(row=0, column=2)

        suggested = ""

        def suggest(*_):
            """The ID follows what is typed above it until the user gives one."""
            nonlocal suggested
            if fields["id"].get() in ("", suggested):
                words = [*fields["organism"].get().lower().split()[:2], fields["accession"].get().strip()]
                suggested = "".join(c for c in "_".join(filter(None, words)) if c.isascii() and c.isalnum() or c in "._-").lstrip("._-")[:64]
                fields["id"].set(suggested)
        for key in ("organism", "accession"):
            fields[key].trace_add("write", suggest)
        keep_unplaced, phix = tk.BooleanVar(value=False), tk.BooleanVar(value=True)
        ttk.Checkbutton(frame, text=t("Keep unplaced contigs (they may carry bacterial DNA)"),
                        variable=keep_unplaced).grid(row=4, column=0, columnspan=3, sticky="w", pady=px(6, 0))
        ttk.Checkbutton(frame, text=t("Add PhiX (Illumina control)"), variable=phix).grid(
            row=5, column=0, columnspan=3, sticky="w")
        by_default = t("By default the index holds the chromosomes and the mitochondrion. “Check "
                       "FASTA” shows what the file holds.")
        summary = tk.StringVar(value=by_default)
        ttk.Label(frame, textvariable=summary, wraplength=px(620), style="Muted.TLabel").grid(
            row=6, column=0, columnspan=3, sticky="w", pady=px(8, 0))
        buttons = ttk.Frame(frame)
        buttons.grid(row=7, column=0, columnspan=3, sticky="e", pady=px(10, 0))

        asked = []          # one for every question; what is said of the file is dropped when it is another one

        def another(*_):
            asked.append(None)
            summary.set(by_default)
        for variable in (fields["fasta"], keep_unplaced):
            variable.trace_add("write", another)

        def check():
            if not fields["fasta"].get():
                return
            asked.append(None)
            summary.set(t("Reading the FASTA…"))
            number, arguments = len(asked), ["summarize", fields["fasta"].get(), "--json", *(["--keep-unplaced"] if keep_unplaced.get() else [])]

            def work():
                try:
                    answer = self.linux.run_json(*arguments)
                except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
                    answer = i18n.runtime(str(error))
                return lambda: tell(number, answer)
            self._later("fasta", work)

        def tell(number, data):
            if number != len(asked) or not dialog.winfo_exists():
                return
            if isinstance(data, str):
                summary.set(data)
                return
            kinds = ", ".join(f"{kind}: {i18n.number(v['sequences'])}" for kind, v in data["kinds"].items())
            text = t("Sequences: {count} ({kinds}); into the index: {kept} ({letters} letters); memory to "
                     "build ≈ {memory} GiB.", count=i18n.number(data["sequences"]), kinds=kinds, kept=i18n.number(data["kept_sequences"]),
                     letters=i18n.number(data["kept_letters"]),
                     memory=i18n.number(data["index_memory_mb"] / 1024, 1))
            summary.set(text + "".join("\n⚠ " + i18n.runtime(warning) for warning in data["warnings"]))

        def build():
            if not all(fields[key].get().strip() for key in fields):
                summary.set(t("Fill in every field."))
                return
            if self.process is not None:        # started in the main window while this dialog was open
                summary.set(t("A job is running"))
                return
            arguments = ["host-build", "--fasta", fields["fasta"].get(), "--id", fields["id"].get().strip(),
                         "--organism", fields["organism"].get().strip(), "--accession", fields["accession"].get().strip(),
                         "--threads", self.threads.get()]
            arguments += (["--keep-unplaced"] if keep_unplaced.get() else []) + ([] if phix.get() else ["--no-phix"])
            dialog.destroy()
            self._run(arguments, t("Building host database {id} (Bowtie2; minutes for a bee genome, longer for a fish)…",
                                   id=fields["id"].get().strip()), kind="host")
        ttk.Button(buttons, text=t("Check FASTA"), command=check).pack(side="left")
        ttk.Button(buttons, text=t("Build"), style="Accent.TButton", command=build).pack(side="left", padx=px(8, 0))
        frame.columnconfigure(1, weight=1)

    # ---------------------------------------------------------------- samples
    def _show_samples(self) -> None:
        self.sample_tree.delete(*self.sample_tree.get_children())
        for index, (name, first, second) in enumerate(self.samples):
            self.sample_tree.insert("", "end", iid=str(index), values=(name, Path(first).name, Path(second).name if second else "—"))
        theme.stripe(self.sample_tree)
        count = len(self.samples)
        self.sample_tree.configure(height=min(8, max(4, count)))     # more than eight scroll
        self.samples_empty.see()
        self.count_text.set("" if not count else t("Samples: {count}", count=count) + ", " + (
            t("pairs R1 + R2") if self.samples[0][2] else t("single files")))

    def _sample_files(self, event) -> str:
        """The full paths of the sample under the mouse: the table shows the names only."""
        row = self.sample_tree.identify_row(event.y) if event is not None else ""
        return "\n".join(path for path in self.samples[int(row)][1:] if path) if row else ""

    def add_sample(self) -> None:
        from metapool.cleaner.cli import pair_label
        from metapool.gui.samples import split_suffix
        first = filedialog.askopenfilename(parent=self.root, title=t("Sample: R1 file or single-end reads"))
        if not first:
            return
        second = None
        if messagebox.askyesno(t("Paired reads"), t("Does this sample have a paired R2 file?"), parent=self.root):
            second = filedialog.askopenfilename(parent=self.root, title=t("Sample: paired R2 file")) or None
            if second is None:
                return
        if self.samples and (second is None) != (self.samples[0][2] is None):
            messagebox.showinfo(NAME, t("All samples of one cleaning are of one kind: single-end or pairs."), parent=self.root)
            return
        if second is not None and Path(first) == Path(second) or self._listed(first, second):
            messagebox.showinfo(NAME, t("This file is already in the list, or was chosen as both R1 and R2."), parent=self.root)
            return
        name = (split_suffix(Path(first).name) or (Path(first).stem, ""))[0]
        if second is not None:      # S1 for S1_R1 and S1_R2, as a folder's samples and the command line have it
            name = pair_label(name, Path(first), Path(second))
        self.samples.append((name, first, second))
        self._show_samples()

    def add_folder(self) -> None:
        from metapool.gui.samples import pair_by_common_name, read_files
        folder = filedialog.askdirectory(parent=self.root, title=t("Folder with the samples' reads"))
        if not folder:
            return
        pairs, singles, labels = pair_by_common_name(read_files(folder))
        if not pairs and not singles:
            messagebox.showinfo(NAME, t("The folder has no suitable FASTA or FASTQ files."), parent=self.root)
            return
        paired = bool(pairs)
        if pairs and singles:
            paired = messagebox.askyesno(NAME, t(
                "Found R1/R2 pairs: {pairs}, single files: {singles}. All samples of one analysis are of one "
                "kind. Add the pairs? (“No” adds the single files.)", pairs=len(pairs), singles=len(singles)), parent=self.root)
        if self.samples and (self.samples[0][2] is not None) != paired:
            messagebox.showinfo(NAME, t("All samples of one cleaning are of one kind: single-end or pairs."), parent=self.root)
            return
        found = ([(label, str(a), str(b)) for (a, b), label in zip(pairs, labels)] if paired
                 else [(label, str(path), None) for path, label in singles])
        self.samples += [sample for sample in found if not self._listed(*sample[1:])]
        self._show_samples()

    def _listed(self, *files: str | None) -> bool:
        """Whether one of the files is in the list already: its reads would be cleaned and counted twice."""
        there = {Path(path) for sample in self.samples for path in sample[1:] if path}
        return any(path and Path(path) in there for path in files)

    def remove_sample(self) -> None:
        chosen = {int(item) for item in self.sample_tree.selection()}
        self.samples = [sample for index, sample in enumerate(self.samples) if index not in chosen]
        self._show_samples()

    def clear_samples(self) -> None:
        self.samples = []
        self._show_samples()

    # ---------------------------------------------------------------- running
    def start_cleaning(self) -> None:
        host = self._selected_host()
        problems = [text for wrong, text in ((self.linux is None, t("No MetaPool Linux runtime.")),
                                             (host is None, t("Choose a host database.")),
                                             (not self.samples, t("Add samples.")))
                    if wrong]
        if problems:
            messagebox.showinfo(NAME, "\n".join(problems), parent=self.root)
            return
        table = self.project_root / "work" / f".metacleaner-samples-{uuid.uuid4().hex}.tsv"      # another window may begin in the same second
        try:
            self.out_folder.mkdir(parents=True, exist_ok=True)
            table.parent.mkdir(parents=True, exist_ok=True)
            # A row of such a table whose first letter is `#` is a remark, passed over when it is read
            # (metapool.cli.read_samples), so a sample whose name begins with it is written after a space,
            # which the reader strips off again: no sample of the window's list is left out of the cleaning.
            table.write_text("".join(f"{' ' if name.startswith('#') else ''}{name}"
                                     f"\t{linux_form(Path(first))}\t{linux_form(Path(second)) if second else ''}\n"
                                     for name, first, second in self.samples), encoding="utf-8-sig")       # as it is read: a name may begin with that sign too
        except OSError as error:  # a drive that is not there: the button did nothing, without a word
            self.say(t("Not done: {reason}", reason=error), failed=True)
            return
        self._table = table
        arguments = ["clean", "--host", host["id"], "--samples", linux_form(table), "--out", linux_form(self.out_folder),
                     "--per-sample", "--threads", self.threads.get(), *(["--keep-host"] if self.keep_host.get() else [])]
        self._run(arguments, t("Cleaning samples: {count}…", count=len(self.samples)), kind="clean")

    def _progress(self, event: dict) -> None:
        if event["event"] == "sample":
            self.say(t("Sample {number} of {total}: {label}…", number=event["number"], total=event["total"], label=event["label"]))
            if event["total"] > 1:
                self.share((event["number"] - 1) / event["total"])
        elif event["event"] == "held":
            self.say(t("Another program holds a file of the results (OneDrive, an antivirus). Waiting…"))
        elif event["event"] == "sample_done":
            self.refresh_cleaned()
        elif event["event"] == "refused":
            self.say(event["message"], failed=True)

    def _done(self, kind: str, code: int, reason: str) -> None:
        self._drop_table()
        if kind == "clean":
            self.refresh_cleaned()
        if code:
            self.not_done(reason)
        elif kind == "clean":
            self.say(t("Done. Each sample is in its own folder in {path}", path=windows_path(self.out_folder)))
            self.tabs.select(2)
        else:
            self.say(t("The host database is ready."))
            self.refresh_hosts()

    # ---------------------------------------------------------------- what is cleaned
    def refresh_cleaned(self) -> None:
        self._later("cleaned", lambda: provenance.cleaning_folders(self.out_folder))

    def _show_cleaned(self) -> None:
        self.result_tree.delete(*self.result_tree.get_children())
        for one in self.cleaned:
            self.result_tree.insert("", "end", values=(
                one["label"], t("paired") if one["paired"] else t("single"), one["host"], i18n.number(one["records"]), i18n.number(one["removed"]),
                i18n.percent(100 * one["removed"] / one["records"], 2) if one["records"] else "", i18n.number(one["kept"]), self._when(one["finished"])))
        theme.stripe(self.result_tree)
        self.cleaned_empty.see()

    @staticmethod
    def _when(finished: str) -> str:
        try:
            return f"{datetime.fromisoformat(finished).astimezone():%Y-%m-%d %H:%M}"
        except ValueError:
            return ""

    def open_out(self) -> None:
        self.open_folder(self.out_folder)


def main(project_root: str | Path) -> int:
    return program.open_window(CleanerApp, project_root)
