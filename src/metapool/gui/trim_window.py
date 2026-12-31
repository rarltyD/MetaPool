"""«Trim…» on the page of a new analysis: the adapters and poor ends are cut off the reads of the listed samples.

The work is `metapool trim` in Linux (trim/cli.py), started as the windows of the other programs start theirs. It writes a new
folder; the samples' own files are only read. When all of them are done, the new files take their places in the list.
"""

from __future__ import annotations

import contextlib
from datetime import datetime
import json
from pathlib import Path
import subprocess
import threading
import tkinter as tk
from tkinter import filedialog, ttk
import uuid

from metapool.cleaner.cli import pair_label
from metapool.core.winpaths import public_path
from metapool.gui import i18n, program, smooth, widgets
from metapool.gui.i18n import t
from metapool.gui.samples import split_suffix
from metapool.gui.theme import px
from metapool.platform.process import ProcessCancelled
from metapool.trim.provenance import CLEANED_BEFORE, seem_cleaned
from metapool.trim.reads import TrimError
from metapool.trim.trim import KINDS, Settings, adapters_named

FOLDER = "MetaPool-trimmed"         # in the MetaPool folder, where another one is not chosen
REMEMBERED = "trim_folder"          # the chosen one, among the window's settings
PAGE = "trimming.html"


class Linux(program.Linux):
    package = "trim"


def common_name(first: str, second: str | None) -> str:
    """S1 for S1_R1.fastq.gz and S1_R2.fastq.gz, as «From folder…» names its samples."""
    name = (split_suffix(Path(first).name) or (Path(first).stem, ""))[0]
    return pair_label(name, Path(first), Path(second)) if second else name


def run(linux: program.Linux, arguments: list[str], table: Path, rows: str, stop: threading.Event, tell) -> dict:
    """Runs the command to its end and returns what it said last; `tell` gets every line of it. Raises with its words when it did not end well.
    `table` is its list of the samples, of these `rows`: it comes and goes with the command, for a window closed meanwhile would leave it."""
    try:
        table.parent.mkdir(parents=True, exist_ok=True)
        table.write_text(rows, encoding="utf-8-sig")       # as it is read: a name may begin with that sign too
        return _run(linux, arguments, stop, tell)
    finally:
        with contextlib.suppress(OSError):
            table.unlink(missing_ok=True)


def _run(linux: program.Linux, arguments: list[str], stop: threading.Event, tell) -> dict:
    process, errors, last = linux.start(*arguments), [], {}
    reading = threading.Thread(target=lambda: errors.append(process.stderr.read()), daemon=True)

    def stopping() -> None:
        while process.poll() is None:
            if stop.wait(0.2):
                try:
                    process.stdin.close()       # its «Stop»
                except OSError:
                    pass
                return
    reading.start()         # beside the lines below: a command that has more to say on one of the two than a pipe holds would wait for good
    threading.Thread(target=stopping, daemon=True).start()
    try:
        for line in process.stdout:
            try:
                last = json.loads(line.decode("utf-8"))
            except ValueError:
                continue
            tell(last)
    except BaseException:       # nobody hears it any more: it does not work on behind the window's back
        with contextlib.suppress(OSError):
            process.stdin.close()
        process.wait()
        raise
    code = process.wait()
    reading.join()
    if code == 0 and last.get("event") == "done":
        return last
    said = last.get("message") or b"".join(errors).decode("utf-8", "replace").strip().rpartition("\n")[2] or t("Exit code {code}", code=code)
    raise (ProcessCancelled if stop.is_set() else RuntimeError)(said)


class TrimWindow:
    """The dialog. Its one request runs as the window's background task, as those of «Debug…» do: app._asked_by is the dialog that
    gets the answers (app._handle_event)."""

    def __init__(self, app, linux: program.Linux | None = None):
        self.app, self.pending, self.done, self.before = app, None, False, None
        self.linux = linux or Linux(app.project_root, app._worker_config_path)
        self.samples = [(" ".join((app._sample_labels.get(first) or common_name(first, second)).split()), first, second)
                        for first, second in app._all_samples()]
        dialog = self.dialog = smooth.dialog(app.root, t("Trim the reads"), grab=True)
        dialog.protocol("WM_DELETE_WINDOW", self.close)
        frame = ttk.Frame(dialog, padding=px(18))
        frame.pack(fill="both", expand=True)
        widgets.Words(frame, first=760, text=t(
            "Adapters and poor ends are cut off the reads, and reads that are then too short or too poor are left out (fastp). The files of "
            "the samples are not changed: the trimmed reads go to a new folder. For shotgun reads of Illumina and MGI, in FASTQ.")).pack(fill="x")
        table, self.tree = widgets.table(frame, (
            ("label", t("Name"), 190, "w", True), ("records", t("Reads or pairs"), 110, "e", False), ("kept", t("Kept"), 110, "e", False),
            ("share", t("Kept, %"), 70, "e", False), ("adapters", t("Adapters"), 190, "w", True), ("state", t("State"), 130, "w", True)),
            height=min(10, max(3, len(self.samples))), selectmode="none")
        table.pack(fill="both", expand=True, pady=px(10, 0))
        for place, (label, _, _) in enumerate(self.samples):
            self.tree.insert("", "end", iid=str(place), values=(label, "", "", "", "", ""))
        self.kinds = {t("Found in the reads"): "auto", **{kind.name: key for key, kind in KINDS.items()}, t("Not cut"): "none"}
        self.adapters, self.tail, self.shortest = tk.StringVar(dialog, next(iter(self.kinds))), tk.StringVar(dialog, "20"), tk.StringVar(dialog, "33")
        row = widgets.Flow(frame, gap=24)
        row.pack(fill="x", pady=px(12, 0))
        self.controls = [
            widgets.field(row, t("Adapters"), lambda cell: ttk.Combobox(cell, textvariable=self.adapters, values=list(self.kinds), width=26), t(
                "The known adapters are looked for in the first reads of each sample. Off pairs an unknown one is cut too, by the overlap of the two "
                "reads. Adapters of your own can be typed here: their letters, those for R1 and for R2 with a comma between.")),
            widgets.field(row, t("Quality of the tails"), lambda cell: ttk.Entry(cell, textvariable=self.tail, width=12), t(
                "A read is cut back from its end until four letters in a row have at least this mean quality. 0: the ends are left as they are.")),
            widgets.field(row, t("Shortest read"), lambda cell: ttk.Entry(cell, textvariable=self.shortest, width=12), t(
                "Reads that are shorter after the trimming are left out, of a pair both. In fewer than 33 letters Kaiju finds nothing: they are 11 "
                "amino acids."))]
        saving = ttk.Frame(frame)
        saving.pack(fill="x", pady=px(12, 0))
        ttk.Label(saving, text=t("Make the new folder in")).pack(side="left")
        kept = i18n.load_setting(app.project_root, REMEMBERED)
        self.parent = tk.StringVar(dialog, kept if isinstance(kept, str) and kept else str(public_path(app.project_root) / FOLDER))
        browse = ttk.Button(saving, text=t("Browse…"), command=self.browse)
        browse.pack(side="right", padx=px(8, 0))
        entry = ttk.Entry(saving, textvariable=self.parent)
        entry.pack(side="left", fill="x", expand=True, padx=px(8, 0))
        self.instead = tk.BooleanVar(dialog, True)
        tick = ttk.Checkbutton(frame, text=t("Then analyse the trimmed reads: put them in the list in place of these"), variable=self.instead)
        tick.pack(anchor="w", pady=px(10, 0))
        self.controls += [entry, browse, tick]
        self.note = tk.StringVar(dialog)
        self.words = widgets.Words(frame, first=760, textvariable=self.note)
        self.words.pack(fill="x", pady=px(10, 0))
        self.bar = ttk.Progressbar(frame, maximum=len(self.samples))
        self.bar.pack(fill="x", pady=px(8, 0))
        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=px(12, 0))
        self.start_button = ttk.Button(buttons, text=t("Trim"), style="Accent.TButton", command=self.start)
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(buttons, text=t("Stop"), command=app.cancel)
        self.stop_button.pack(side="left", padx=px(8, 0))
        self.page_button = ttk.Button(buttons, text=t("Open report"), command=lambda: program.show_file(self.folder / PAGE))
        self.page_button.pack(side="left", padx=px(8, 0))
        ttk.Button(buttons, text=t("Close"), command=self.close).pack(side="right")
        self._buttons()
        cleaned = seem_cleaned(first for _, first, _ in self.samples)
        if cleaned:
            self._say(t(CLEANED_BEFORE, count=cleaned), failed=True)

    def exists(self) -> bool:
        try:
            return bool(self.dialog.winfo_exists())
        except tk.TclError:
            return False

    def _buttons(self) -> None:
        running = self.pending is not None
        for control in (self.start_button, *self.controls):     # once is enough: the list has the trimmed files then
            control.state(["disabled" if running or self.done else "!disabled"])
        self.stop_button.state(["!disabled" if running else "disabled"])
        self.page_button.state(["!disabled" if (self.done or self.before) and not running else "disabled"])

    def _say(self, text: str, *, failed: bool = False) -> None:
        self.note.set(text)
        self.words.configure(style="Warning.TLabel" if failed else "TLabel")

    def browse(self) -> None:
        chosen = filedialog.askdirectory(parent=self.dialog, title=t("Make the new folder in"), mustexist=True)
        if chosen:
            self.parent.set(str(public_path(Path(chosen))))

    # ---------------------------------------------------------------- the work
    def settings(self) -> Settings:
        typed = self.adapters.get().strip()
        numbers = []
        for name, text in ((t("Quality of the tails"), self.tail.get()), (t("Shortest read"), self.shortest.get())):
            if not text.strip().isdecimal():
                raise TrimError("{name}: a whole number is needed", name=name)
            numbers.append(int(text))
        return Settings(self.kinds.get(typed) or typed.upper().replace(" ", "") or "auto", *numbers)

    def start(self) -> None:
        if self.app.busy or self.pending:
            self._say(t("Wait until the current action ends."), failed=True)
            return
        try:
            settings = self.settings()
        except TrimError as error:
            self._say(error.shown(i18n.language()), failed=True)
            return
        parent = Path(self.parent.get().strip() or public_path(self.app.project_root) / FOLDER)
        self.folder = parent / f"trimmed_{datetime.now():%Y%m%d-%H%M%S}"
        table = self.app.project_root / "work" / f".metapool-trim-{uuid.uuid4().hex}.tsv"
        # a row that begins with # is a remark to its reader (metapool.cli.read_samples), and a space before it is stripped off there
        rows = "".join(f"{' ' if label.startswith('#') else ''}{label}\t{program.linux_form(Path(first))}\t{program.linux_form(Path(second)) if second else ''}\n"
                       for label, first, second in self.samples)
        with contextlib.suppress(OSError):          # it is only offered again then
            i18n.save_setting(self.app.project_root, REMEMBERED, str(parent))
        threads = self.app.threads.get().strip()
        arguments = ["--language", i18n.language(), "--samples", program.linux_form(table), "--out", program.linux_form(self.folder),
                     "--adapters", settings.adapters, "--tail-quality", str(settings.tail_quality), "--shortest", str(settings.shortest),
                     *(["--threads", threads] if threads.isdecimal() and int(threads) else [])]
        for place in self.tree.get_children():
            self.tree.item(place, values=(self.samples[int(place)][0], "", "", "", "", ""))
        self.pending, self.before = "trim", None
        self.app._asked_by = self
        self._say(t("Looking at the reads…"))
        self.app.status.set(t("Trimming the reads…"))
        self.bar.configure(value=0)
        linux, stop, send = self.linux, self.app._stop_requested, self.app._send
        self.app._background(lambda: run(linux, arguments, table, rows, stop, lambda event: send("trim_event", event)), "trimmed", cancellable=True, scope="trim")
        self._buttons()

    # ---------------------------------------------------------------- the main window's events
    def handle(self, kind: str, event: dict) -> None:
        if not self.exists():
            return
        if kind == "trim_event" and event["event"] == "sample":
            place = str(event["number"] - 1)
            self.tree.set(place, "state", t("being trimmed…"))
            self.tree.see(place)
            self._say(t("Sample {number} of {total}: {label}…", number=event["number"], total=event["total"], label=event["label"]))
        elif kind == "trim_event" and event["event"] == "sample_done":
            records, kept = event["records"], event["kept"]
            self.tree.item(str(event["number"] - 1), values=(
                self.samples[event["number"] - 1][0], i18n.number(records), i18n.number(kept), i18n.percent(100 * kept / records if records else 0, 1),
                adapters_named(event["adapters"], event["paired"], t), t("trimmed")))
            self.bar.configure(value=event["number"])
        elif kind == "trim_event" and event["event"] == "refused" and "done" in event:      # why, comes as an error after it
            self.before = event["done"], event["asked"]
        elif kind == "trimmed":
            self.done = True
            files = [[str(self.folder / one["file"]) for one in sample["outputs"]] for sample in event["samples"]]
            said = t("Done. The trimmed reads are in {folder}", folder=str(self.folder))
            self.app.status.set(said)
            if self.instead.get():
                new = [(one[0], one[1] if len(one) > 1 else None) for one in files]
                self.app._sample_labels.update({first: label for (first, _), (label, _, _) in zip(new, self.samples)})
                self.app._set_samples(new)
                said += "\n" + t("They have taken the places of the samples in the list.")
            self._say(said)

    def failed(self, error: Exception) -> bool:
        """An error of the work of this window is said here (True), not in a box of the main window."""
        if self.pending is None or not self.exists():
            return False
        for place in self.tree.get_children():
            if self.tree.set(place, "records") == "":
                self.tree.set(place, "state", "")
        said = i18n.runtime(str(error))
        if self.before:         # those that are done stay
            said += "\n" + t("Done before that: {done} of {asked} samples, in {folder}", done=self.before[0], asked=self.before[1], folder=str(self.folder))
        self._say(said, failed=not isinstance(error, ProcessCancelled))
        return True

    def idle(self) -> None:
        self.pending = None
        if self.exists():
            self._buttons()

    def close(self) -> None:
        if self.pending is not None:
            self._say(t("Wait until the current action ends, or press “Stop”."))
            return
        try:
            self.dialog.grab_release()
        except tk.TclError:
            pass
        self.dialog.destroy()
