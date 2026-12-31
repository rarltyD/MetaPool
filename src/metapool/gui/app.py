"""The MetaPool window (10 languages, gui/i18n.py); biological work stays in JobController.

Tk callbacks only copy compact events and at most 200 preview rows. Engine
inspection, hashing, input preparation and Kaiju execute in a worker thread.
"""

from __future__ import annotations

from collections import Counter
import csv
from datetime import datetime
import json
import math
import os
from pathlib import Path
import queue
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Callable

from metapool.core.models import KaijuProfile
from metapool.core.files import replace_with_retry
from metapool.core.winpaths import io_path, public_path
from metapool import kaiju_pins
from metapool.engines.kaiju.adapter import GREEDY_FRONTIER_BUILDS
from metapool import display_version  # noqa: F401  (gui.display_version: one rule for window, CLI, installer)
from metapool.gui import i18n, icon, smooth, start, theme, widgets
from metapool.gui.i18n import t
from metapool.gui.contracts import ProgressEvent
from metapool.gui.shell import Shell
from metapool.gui.theme import px
from metapool.platform import native
from metapool.platform.process import ProcessCancelled
from metapool.platform.unfinished import claims_of
from metapool.results.compare_report import CATEGORY_LABELS
from metapool.runtime import selection
from metapool.runtime.selection import (MEM_IN_PLACE_PATCHSET, MEM_LAST_CHECKPOINT_PATCHSET,  # noqa: F401
                                        MEM_SINGLE_PASS_PATCHSET, MEM_V2_PATCHSET)
from metapool.runtime.jobs import JobController, JobError, JobSpec


def not_installed_text() -> str:
    if native.HERE:
        return t("MetaPool is not installed yet: run install.sh in the program folder, then open MetaPool again.")
    return t("The MetaPool Linux environment is not installed yet: run Install-MetaPool.cmd from the program "
             "folder, then open MetaPool again.")


STATE_LABELS = {
    "prepared": "Prepared", "running": "Running",
    "finalizing": "Saving results", "completed": "Completed",
    "failed": "Failed", "cancelled": "Stopped",
}
MODE_LABELS = {"Single (monolithic) database": "monolithic",
               "MEM: all parts (verifiable replay)": "mem_replay",
               "Greedy: all parts (verifiable frontier)": "greedy_replay"}
PREVIEW_LIMIT = 200
# Rank summaries follow kaiju2table: counts include all descendants.
TAXA_LEVELS = (("final", "Assigned taxa"), ("phylum", "Phylum"), ("class", "Class"),
               ("order", "Order"), ("family", "Family"), ("genus", "Genus"),
               ("species", "Species"))
TAXA_SORT = {"#0": "name", "percent": "objects", "objects": "objects", "rank": "rank", "taxid": "taxid"}
TAXA_PAGE = 100
RANK_EXPORTS = ("Taxa with lineage (TSV)", "Summary at selected level (TSV)")
BATCH_EXPORT = "Sample comparison at level (TSV)"
# categories of the sample comparison (results/compare.py; two of them say «not significant»)
COMPARE_CATEGORIES = CATEGORY_LABELS
COMPARE_DIFFERENCES = ("only_sample", "enriched", "enriched_ns", "depleted_ns", "depleted", "only_control")
READ_FILETYPES = [("Reads", "*.fa *.fna *.fasta *.fq *.fastq *.gz"), ("All files", "*.*")]


def read_filetypes() -> list[tuple[str, str]]:
    return [(t(title), pattern) for title, pattern in READ_FILETYPES]


def mode_for_label(label: str) -> str | None:
    """Execution mode for a (translated) combobox label."""
    return {t(title): mode for title, mode in MODE_LABELS.items()}.get(label)


# the analysis method is chosen with the database (database/methods.py).
METHOD_LABELS = {"By parts (MetaPool)": "parts", "Whole index (Kaiju)": "whole"}
# Kaiju settings that only Greedy reads (-s, -e, -E); MEM greys them out.
GREEDY_ONLY = ("min_score", "mismatches", "evalue")


def method_for_label(label: str) -> str | None:
    return {t(title): method for title, method in METHOD_LABELS.items()}.get(label)


def method_label(method: str) -> str:
    return next(t(title) for title, key in METHOD_LABELS.items() if key == method)
ALL_SAMPLES = "All samples together"
GROUP_LABELS = {"bacteria": "Bacteria", "archaea": "Archaea", "fungi": "Fungi", "eukaryotes": "Other eukaryotes",
                "viruses": "Viruses", "other": "Not in a group", "unclassified": "Unclassified"}


def auto_build(engines: dict, parts: int, search: str, pinned: dict) -> tuple[str, str]:
    """runtime.selection.auto_build with the window's (translated) message."""
    try:
        return selection.auto_build(engines, parts, search, pinned)
    except ValueError:
        raise ValueError(t("This Linux runtime has no Kaiju build for this case. Choose a newer one with "
                           "“Linux version…”.")) from None


def developer_mode(project_root: Path) -> bool:
    """Manual build and execution choice is for MetaPool developers only."""
    return os.environ.get("METAPOOL_DEVELOPER") == "1" or i18n.load_setting(project_root, "developer") is True


def selected_path(text: str) -> Path:
    """Accept Explorer's quoted 'Copy as path' without interpreting commands."""
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] == '"':
        text = text[1:-1]
    return public_path(text)


def cleaning_lines(cleaning: list | None, samples: list[dict], objects, classified) -> list[str]:
    """Run-log lines for samples cleaned by MetaCleaner: before, removed, after, and
    the three denominators of a share. Nothing for samples MetaCleaner did not clean."""
    from metapool.cleaner.provenance import before_cleaning, trimmed_after
    if not cleaning:
        return []
    lines = ["", t("Host removal (MetaCleaner):")]
    for sample, entry in zip(samples, cleaning):
        number = f"{sample['number']:02d}"
        if entry is None:
            lines.append(t("  {number}  {label}: not cleaned by MetaCleaner", number=number, label=sample["label"]))
            continue
        host = entry["host"]
        share = 100 * entry["removed"] / entry["records_before"] if entry["records_before"] else 0.0
        lines.append(t("  {number}  {label}: before cleaning {before}, removed as host {removed} ({share}), "
                       "after cleaning {kept}; host {organism} ({accession}), database {host}",
                       number=number, label=sample["label"], before=entry["records_before"], removed=entry["removed"],
                       share=i18n.percent(share, 2), kept=entry["kept"], organism=host.get("organism"),
                       accession=host.get("accession"), host=host.get("id")))
    before = before_cleaning(cleaning, None)
    if before and trimmed_after(cleaning):
        lines.append(t("Share denominators: all reads before cleaning — {before}; after cleaning and trimming (MetaPool "
                       "input) — {objects}; classified — {classified}.", before=before, objects=objects,
                       classified=classified))
    elif before:
        lines.append(t("Share denominators: all reads before cleaning — {before}; after cleaning (MetaPool "
                       "input) — {objects}; classified — {classified}.", before=before, objects=objects,
                       classified=classified))
    return lines


def history_state_label(record: dict, *, active: bool) -> str:
    """A running/finalizing state with no live owner is an interrupted job.

    The worker reports can_resume only when no process holds the job's lock;
    showing its last stage («Saving results») would suggest progress.
    """
    state = record.get("state")
    if state in {"running", "finalizing"} and record.get("can_resume") and not active:
        return t("Interrupted — can be resumed")
    return t(STATE_LABELS.get(state, state))


def history_started(run_id: str) -> str:
    """Run IDs start with the local start time: 20261020-194320-… → 2026-10-20 19:43."""
    try:
        day, clock = run_id.split("-")[:2]
        return f"{day[:4]}-{day[4:6]}-{day[6:8]} {clock[:2]}:{clock[2:4]}"
    except (ValueError, IndexError):
        return ""


def records(description: dict) -> str:
    """How many proteins a database holds, when its description says so."""
    count = description.get("record_count")
    return i18n.number(count) if isinstance(count, int) else "—"


def history_mode(record: dict) -> str:
    """The Kaiju mode of a job and how it went through the database."""
    spec = record.get("spec") or {}
    search = str((spec.get("profile") or {}).get("mode") or "Kaiju").upper().replace("GREEDY", "Greedy").replace("KAIJU", "Kaiju")
    if spec.get("mode") == "monolithic":
        return t("{mode}, whole index", mode=search)
    return t("{mode}, by parts", mode=search) if spec.get("mode") in ("mem_replay", "greedy_replay") else search if spec else ""


def history_samples(record: dict) -> str:
    spec = record.get("spec") or {}
    return str(1 + len(spec.get("extra_samples") or ())) if spec else ""


def open_path(path: Path) -> None:
    """Open an existing local path without shell command interpolation."""
    path = io_path(path).resolve(strict=True)
    if sys.platform == "win32":
        os.startfile(str(public_path(path)))
    else:
        program = "open" if sys.platform == "darwin" else "xdg-open"
        try:
            subprocess.Popen([program, str(path)], start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except FileNotFoundError:
            raise ValueError(t("This Linux has no xdg-open (package xdg-utils), so MetaPool cannot open {path}; open it "
                               "yourself.", path=path)) from None


def not_of_results(destination: Path) -> None:
    """A file of an analysis's results is certified, and a turn kept only in its folder has no other copy: nothing is
    saved over it, whatever was agreed to in the file dialog."""
    from metapool.results.folder import is_result
    destination = io_path(destination).resolve()
    if destination.exists() and is_result(destination):
        raise ValueError(t("This file belongs to the results of an analysis: choose another name or folder."))


def export_result(source: Path, destination: Path) -> None:
    """Publish a copy atomically; never truncate the source or an old export."""
    source = io_path(source).resolve(strict=True)
    destination = io_path(destination).resolve()
    if source == destination:
        raise ValueError(t("The result is already in the selected file."))
    not_of_results(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=destination.name + ".", suffix=".tmp",
                                             dir=destination.parent)
    try:
        with os.fdopen(descriptor, "wb") as outgoing, source.open("rb") as incoming:
            shutil.copyfileobj(incoming, outgoing, length=1024 * 1024)
            outgoing.flush()
            os.fsync(outgoing.fileno())
        replace_with_retry(temporary, destination)
    finally:
        Path(temporary).unlink(missing_ok=True)


def readable_error(error: Exception) -> str:
    message = str(error)
    # Checks read the technical text; the user sees it in the chosen language.
    shown = i18n.runtime(message)
    stopped, by_name = isinstance(error, ProcessCancelled), message.rstrip(". ").endswith("Analysis was cancelled")
    if stopped or by_name or "ProcessCancelled" in message:
        # The user pressed Stop: not a failure, and nothing technical to read.
        if "Database build" in message:
            return t("Database build stopped as requested; the unfinished version is not added.")
        if "Input preparation stopped" in message:
            return t("Preparation stopped as requested; no job was created.")
        if "Result transfer stopped" in message:
            return t("Result transfer stopped; the finished result is kept and can be opened again.")
        if stopped and not by_name:     # the window's own words for it, or Linux's, which say no more than this
            return t("Stopped") if message == "Request was cancelled" else shown
        return t("Analysis stopped as requested; completed parts are kept and the job can be resumed.")
    if "execution environment changed" in message:
        return t("The pinned Python or system in Linux has changed. Choose a verified version with “Linux version…”. ") + shown
    if "Prepared FASTA" in message or "Prepared protein" in message:
        return t("Check the protein FASTA: headers must look like accession_taxid, and the taxid must exist in nodes.dmp. ") + shown
    if "absent from pinned taxonomy" in message:
        return t("A protein taxid is missing from the selected nodes.dmp. Check that proteins and taxonomy belong together. ") + shown
    if "Database ID already exists" in message or "Database package already exists" in message:
        return t("A database version with this ID already exists. Enter a new ID; the existing database is kept. ") + shown
    if getattr(error, "winerror", None) == 4551 or "WinError 4551" in message:
        return t("Windows blocked the selected executable. You can choose another available Kaiju build. ") + shown
    if "Monolithic analysis requires" in message:
        return t("A single-database run needs a package with one complete index. For several parts choose the verifiable replay of that mode.")
    if "greedy_replay_v1" in message:
        return t("This Linux worker version does not support Greedy over all parts. Choose a compatible version with “Linux version…”. ") + shown
    if "Required Kaiju patchset" in message:
        return t("This mode needs its own Kaiju build with the required patchset; an ordinary build cannot replace it. ") + shown
    if "WSL adapter is not implemented" in message:
        return t("This build is for Linux. Connect the Linux worker through WSL and choose a build from its catalogue.")
    if "Insufficient free disk" in message or "disk space" in message.lower():
        return t("Not enough free disk space for working files and results. Free some space and resume the saved job. ") + shown
    if "Actual Kaiju" in message:
        return t("The Kaiju executable does not match its description or lacks a required feature. Choose a compatible build. ") + shown
    if isinstance(error, FileNotFoundError):
        return t("The selected file or folder was not found. Check the paths to the reads, database and engine. ") + shown
    if isinstance(error, PermissionError) or "Permission denied" in message:
        return t("No access to the selected file or folder. Choose an accessible folder for data and results. ") + shown
    if "Database is not a complete" in message:
        return t("The selected database is not ready or its format is not supported. A fully prepared package with database.json is required.")
    if "Pinned" in message or "Cannot resume" in message:
        return t("A pinned file has changed or is missing. Resuming with different data is not allowed; create a new job. ") + shown
    if "memory limit" in message.lower() or "resident memory" in message.lower():
        return t("Stopped by the memory limit. ") + shown
    return shown


def preview_rows(path: Path, limit: int = PREVIEW_LIMIT) -> list[list[str]]:
    """Bounded TSV preview; malformed or huge individual rows are bounded too."""
    rows = []
    with io_path(path).open(encoding="utf-8", errors="replace", newline="") as stream:
        for _ in range(limit):
            line = stream.readline(32769)
            if not line:
                break
            if len(line) > 32768 and not line.endswith("\n"):
                raise ValueError(t("A result line is too long for the preview."))
            # Up to 10 columns: the objects table adds taxon name, rank and path.
            rows.append([value[:500] for value in next(csv.reader([line], delimiter="\t"))[:10]])
    return rows


class MetaPoolApp:
    def __init__(self, root: tk.Tk, project_root: str | Path,
                 controller: JobController | None = None, *, worker_config_path: str | Path | None = None,
                 language: str | None = None):
        self.root = root
        self.project_root = io_path(project_root).resolve()
        # Language is fixed for the window's lifetime; a change applies on restart.
        i18n.set_language(language or i18n.load_preference(self.project_root))
        self.events: queue.Queue[tuple[str, object]] = queue.Queue(maxsize=256)
        self.controller = controller or JobController(self.project_root, on_progress=self._progress)
        self._local_controller = self.controller
        self._wsl_controller = None
        self._wsl_catalog: dict = {}
        self._worker_config_path = io_path(worker_config_path) if worker_config_path is not None else self.project_root / "wsl-worker.json"
        # all work runs in Linux (WSL); the Windows (Cygwin) backend was removed.
        self._wsl_required = controller is None
        self._operation_scope = None
        self._shutdown_started = False
        self._asked_by = None       # the dialog whose request runs («Debug…», «Trim…»): its answers go there
        self._worker: threading.Thread | None = None
        self._run_id: str | None = None
        self._busy, self._busy_since, self._failed = False, None, False
        self._result_base: tuple[dict, Path] | None = None      # the open result: its record and folder
        self._view_result: Path | None = None
        self._closing = False
        self._closed = False
        self._connect_again = False         # this window was asked for while it was closing
        self._poll_id: str | None = None
        self._history: dict[str, dict] = {}
        self._stop_requested = threading.Event()
        self._report: dict = {}
        self._taxa_offset = 0
        self._taxa_total = 0
        self.export_kind = tk.StringVar(value=t("Reads (TSV)"))
        self.form_controls: list[ttk.Widget] = []       # grey while something runs
        self.linux_controls: list[ttk.Widget] = []      # these also while Linux is being connected
        self.input1 = tk.StringVar()
        self.input2 = tk.StringVar()
        self.database = tk.StringVar()
        self.engine = tk.StringVar()
        self.execution = tk.StringVar(value=t("Single (monolithic) database"))
        self.method = tk.StringVar(value=method_label("parts"))
        self.mode = tk.StringVar(value="MEM")
        self.min_length = tk.StringVar(value="11")
        self.min_score = tk.StringVar(value="65")
        self.mismatches = tk.StringVar(value="3")
        self.evalue = tk.StringVar(value="0.01")
        # Kaiju scales with threads: one thread on a 16-core PC was many times slower.
        self.threads = tk.StringVar(value=str(max(1, (os.cpu_count() or 2) - 1)))
        self.ram_gb = tk.StringVar(value="4")
        self.seg = tk.BooleanVar(value=True)
        self.status = tk.StringVar(value=t("Choose reads, a database and a Kaiju build."))
        self.progress_text = tk.StringVar()
        self.result_info = tk.StringVar(value=t("The result appears once the job has fully completed."))
        self.database_info = tk.StringVar(value=t("A prepared database folder with database.json is required."))
        self.engine_info = tk.StringVar()
        self.capabilities_info = tk.StringVar()
        self.wsl_info = tk.StringVar(value=t("Compute environment: Linux (WSL) is not connected yet."))
        self._wsl_snapshot: dict | None = None
        self.mode_info = tk.StringVar()
        self.memory_hint = tk.StringVar(value=t("At least one database part; see “Check readiness”."))
        self._verified_engines: dict[str, dict] = {}
        self._failed_engine_checks: dict[str, str] = {}
        self.developer = developer_mode(self.project_root)
        self._auto_error: str | None = None
        self._build()
        self.refresh_packages()
        self.refresh_history()
        self.mode.trace_add("write", lambda *_: self._describe_mode())
        for variable in (self.mode, self.database, self.method):
            variable.trace_add("write", lambda *_: self._auto_select())
        self.mode.trace_add("write", lambda *_: self._apply_mode_fields())
        self.method.trace_add("write", lambda *_: self._describe_database())
        self.execution.trace_add("write", lambda *_: self._describe_mode())
        self.database.trace_add("write", lambda *_: self._describe_database())
        self.engine.trace_add("write", lambda *_: self._describe_engine())
        for variable in (self.database, self.engine, self.method, self.mode):
            variable.trace_add("write", lambda *_: self._refresh_setup_summary())
        self._refresh_setup_summary()
        self._apply_mode_fields()
        self._describe_mode()
        for variable in (self.ram_gb, self.threads, self.database, self.mode, self.execution):
            variable.trace_add("write", lambda *_: self._describe_memory())
        self._describe_memory()
        self._poll_id = self.root.after(100, self._poll)
        if self._wsl_required and self._worker_config_path.is_file():
            self.start_button.state(["disabled"])
            self.root.after(150, self.connect_wsl)
        elif self._wsl_required:
            # No Linux runtime installed yet: say so in the window, not in an error box.
            self.start_button.state(["disabled"])
            self.status.set(not_installed_text())
            self.wsl_info.set(not_installed_text())

    def _show_window(self) -> None:
        """Bring this window to the front (another start asked for it). One that is being closed stays open instead."""
        self._closing = False       # Linux was being left already: «worker_closed» connects it again
        smooth.front(self.root)

    @property
    def busy(self) -> bool:
        """Until its last event is handled: between the end of the thread and that, what began then was unlocked by the
        end of what came before it."""
        return self._busy or self._worker is not None and self._worker.is_alive()

    def _build(self) -> None:
        """A menu at the left, the page of the section, and a bar below with the state and the start (gui/shell.py)."""
        self.root.title(t("MetaPool — metagenomic read classification"))
        theme.select(theme.saved(self.project_root))
        theme.apply(self.root)
        start.opening_size(self.root)
        try:
            self._icons = icon.apply(self.root)
        except tk.TclError:
            self._icons = []
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)
        self.shell = shell = Shell(self.root, "MetaPool", self.status, project_root=self.project_root,
                                   on_language=self._change_language, on_section=self._show_state)
        shell.grid(row=0, column=0, sticky="nsew")
        self.tabs, self._nav_buttons, self.backend_state = shell.pages, shell.buttons, shell.linux_text
        self.language_choice, self.language_box, self.look_button = shell.language_choice, shell.language_box, shell.look_button
        self.progress, self.progress_note = shell.progress, shell.note
        self.progress_text.trace_add("write", lambda *_: self._tick(force=True))
        self.start_button = ttk.Button(shell.actions, text=t("Start analysis"), command=self.start, style="Side.Accent.TButton")
        self.check_button = ttk.Button(shell.actions, text=t("Check readiness"), command=self.preflight, style="Side.TButton")
        self.linux_controls.append(self.check_button)
        self.cancel_button = ttk.Button(shell.actions, text=t("Stop"), command=self.cancel, state="disabled", style="Side.TButton")
        self.run_page = widgets.ScrollPage(self.tabs, padding=widgets.PAGE)
        self.setup_tab = widgets.ScrollPage(self.tabs, padding=widgets.PAGE)
        self.history_tab = ttk.Frame(self.tabs, style="Page.TFrame", padding=px(*widgets.PAGE))
        self.result_tab = ttk.Frame(self.tabs, style="Page.TFrame", padding=px(*widgets.PAGE))
        for page, text, picture in ((self.run_page, t("New analysis"), "new"), (self.setup_tab, t("Database & runtime"), "database"),
                                    (self.history_tab, t("Jobs"), "jobs"), (self.result_tab, t("Results"), "results")):
            shell.add(page, text, picture)
        self._build_form()
        self._build_setup()
        self._build_history()
        self._build_result()
        shell.mark()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.report_callback_exception = start.Unexpected(self.root, "MetaPool", self._say_failed)

    def _first_step(self) -> str:
        """What to do next, once Linux has answered."""
        if self._wsl_catalog.get("databases"):
            return t("Choose a database and add samples.")
        return t("Linux is ready. Install the tiny example or choose a database from the catalogue.")

    def _show_state(self) -> None:
        """The bar below the page: the buttons this page and this moment need, and how far a run is."""
        first = str(self.tabs.select()) == str(self.run_page)
        running = self._busy and self._operation_scope in ("analysis", "database")
        buttons = [self.cancel_button] if self._busy and not self._connecting else [self.check_button] if first else []
        if first and not running:
            buttons.append(self.start_button)
        self.shell.offer(*buttons, running=running, failed=self._failed)
        self.shell.linux(True if self.using_wsl else None if self._connecting else False)

    @property
    def _connecting(self) -> bool:
        """Linux is being started: the form can be filled meanwhile."""
        return self._busy and self._operation_scope == "connect"

    def _tick(self, *, force: bool = False) -> None:
        """Once a second while something runs: how long it has been running."""
        started = self._busy_since
        seconds = int(time.monotonic() - started) if started is not None else 0
        if not force and seconds == getattr(self, "_shown_seconds", None):
            return
        self._shown_seconds = seconds
        words = [self.progress_text.get(), t("time {time}", time=f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}")]
        note = ", ".join(word for word in words if word)
        if self._operation_scope == "analysis" and self._run_id:       # before that there is no job to resume
            note += " (" + t("if stopped, what is done is kept and the analysis can be resumed") + ")"
        self.progress_note.set(note)

    def _build_form(self) -> None:
        page = self.run_page.inside
        # every sample is a row of one table (sample 1 too), added one by
        # one or found in a folder with its R1/R2 mates paired by name.
        self.batch_info, self.batch_count = tk.StringVar(), tk.StringVar()
        samples = widgets.Block(page, t("Samples"), help=self.batch_info, padding=0)
        samples.pack(fill="x", pady=px(0, widgets.GAP))
        for text, action in ((t("Add sample…"), self._add_batch_sample),
                             (t("From folder…"), self._add_folder_samples),
                             (t("From MetaCleaner…"), self._add_metacleaner_samples),
                             (t("Trim…"), self.open_trim),
                             (t("Remove"), self._remove_batch_sample),
                             (t("Clear"), self._clear_batch_samples)):
            self.form_controls.append(samples.tool(text, action, gap=18 if action in (self.open_trim, self._remove_batch_sample) else None))
        self.samples_table, self.samples_tree = widgets.table(samples.body, (
            ("number", t("No."), 40, "center", False), ("label", t("Name"), 170, "w", True), ("r1", "R1", 250, "w", True),
            ("r2", "R2", 250, "w", True), ("size", t("Size"), 90, "e", False)), height=4, edge=False, about=self._sample_files)
        self.samples_table.pack(fill="x")
        self._renaming: tuple[ttk.Entry, str] | None = None        # the name being changed, and its sample's R1
        self.samples_tree.bind("<Double-1>", self._rename_at_pointer)
        self.samples_tree.bind("<F2>", self._rename_selected)
        self.samples_empty = widgets.Empty(self.samples_tree, self.batch_info)      # what to add
        widgets.rule(samples.body)
        # an analysis in turns — as many samples at a time as the disk holds
        self.in_turns = tk.BooleanVar(value=False)
        foot = ttk.Frame(samples.body, padding=px(14, 6, 14, 7))
        foot.pack(fill="x")
        turns_box = ttk.Checkbutton(foot, text=t("Run in turns that fit the disk"), variable=self.in_turns)
        turns_box.pack(side="left")
        self.form_controls.append(turns_box)
        widgets.Help(foot, t(
            "MetaPool counts the reads of every sample, splits the samples into turns that fit "
            "the free disk — the largest first — and runs the turns one after another. When a "
            "turn is finished and the window's copy of its results is verified, its copy in "
            "Linux is deleted to make room for the next turn. With a results folder chosen, "
            "each turn is kept only there: the window's copy is deleted too, once the saved "
            "one is checked.")).pack(side="left", padx=px(4, 0))
        ttk.Label(foot, textvariable=self.batch_count, style="Muted.TLabel").pack(side="right")
        self._batch_samples: list[tuple[str, str | None]] = []
        self._sample_labels: dict[str, str] = {}
        self._sample_sizes: dict[str, int | None] = {}
        for variable in (self.input1, self.input2):
            variable.trace_add("write", lambda *_: self._refresh_batch_samples())
        self._refresh_batch_samples()

        # The database, the build and the runtime live on their own page; here only what is chosen.
        chosen = widgets.Block(page, t("Database"))
        chosen.pack(fill="x", pady=px(0, widgets.GAP))
        chosen.tool(t("Change…"), lambda: self.tabs.select(self.setup_tab))
        self.setup_summary = tk.StringVar()  # full one-line text (journal, tests)
        self.selected_database_name = tk.StringVar()
        self.selected_engine_text = tk.StringVar()
        self.database_line = tk.StringVar()
        self.database_warning = tk.StringVar()
        ttk.Label(chosen.body, textvariable=self.selected_database_name, style="Strong.TLabel").pack(anchor="w")
        line = widgets.Words(chosen.body, textvariable=self.database_line, style="Muted.TLabel")
        line.pack(fill="x")
        widgets.Tip(line, self.selected_engine_text)
        self._database_warning_line = widgets.Words(chosen.body, textvariable=self.database_warning, style="Warning.TLabel")

        settings = widgets.Block(page, t("Search settings"))
        settings.pack(fill="x", pady=px(0, widgets.GAP))
        row = widgets.Flow(settings.body, gap=30, line_gap=8)
        row.pack(fill="x")
        self._setting_controls: dict[str, ttk.Widget] = {}
        mode = self._setting(row, t("Kaiju mode"), t("MEM: exact matches; Greedy: substitutions, scored."),
                             lambda cell: widgets.segments(cell, self.mode, (("MEM", "MEM"), ("Greedy", "Greedy"))))
        self.mode_buttons = mode.buttons
        self.form_controls += mode.buttons
        self._entry_setting(row, t("CPU threads"), t("CPU cores for Kaiju; usually all but one."), self.threads)
        self._entry_setting(row, t("Kaiju memory limit (GiB)"),
                            t("At least one database part; see “Check readiness”."), self.ram_gb)
        self.memory_line = widgets.Words(settings.body, textvariable=self.memory_hint, style="Muted.TLabel")
        self.memory_line.pack(fill="x", pady=px(8, 0))
        # The rest rarely changes: one line says what is set, a click opens the fields.
        fold = ttk.Frame(settings.body)
        fold.pack(fill="x", pady=px(8, 0))
        self.more_button = ttk.Button(fold, style="Link.TButton", compound="left", command=self._fold_settings, cursor="hand2")
        self.more_button.pack(side="left", anchor="n")
        self.more_line = tk.StringVar()
        self._more_words = widgets.Words(fold, textvariable=self.more_line, style="Muted.TLabel")
        self.more_settings = row = widgets.Flow(settings.body, gap=30, line_gap=8)
        self._entry_setting(row, t("Min. length (aa)"), t("Shortest match in amino acids (-m); usually 11."),
                            self.min_length, "min_length")
        self._entry_setting(row, t("Min. Greedy score"), t("Greedy: lowest BLOSUM62 score (-s); usually 65."),
                            self.min_score, "min_score")
        self._entry_setting(row, t("Mismatches"), t("Greedy: substitutions allowed (-e); usually 3."),
                            self.mismatches, "mismatches")
        self._entry_setting(row, t("Max. E-value"), t("Greedy: filters chance matches (-E); usually 0.01."),
                            self.evalue, "evalue")
        # How the parts are visited: chosen automatically in Linux, shown without it and to a developer.
        self.execution_box = self._setting(
            row, t("Execution"), t("How parts are visited; automatic in Linux."),
            lambda cell: ttk.Combobox(cell, textvariable=self.execution, state="readonly", width=36,
                                      values=tuple(t(title) for title in MODE_LABELS)))
        self.form_controls.append(self.execution_box)
        self._execution_cells = [self.execution_box.master]
        cell = ttk.Frame(row, padding=px(0, 25, 0, 0))        # on the line of the fields beside it
        seg = ttk.Checkbutton(cell, text=t("SEG low-complexity filter"), variable=self.seg)
        seg.pack(side="left")
        self.form_controls.append(seg)
        widgets.Help(cell, t("Skip low-complexity protein stretches (-x); recommended.")).pack(side="left", padx=px(4, 0))
        row.add(cell)
        for variable in (self.min_length, self.min_score, self.mismatches, self.evalue, self.seg, self.mode):
            variable.trace_add("write", lambda *_: self._describe_more())
        self._describe_more()
        self._show_fold()

        saving = widgets.Block(page, t("Save results to"), help=t(
            "When the analysis finishes, tables, Krona, the report and the run log are "
            "saved there. Without a folder, save from the Results tab."))
        saving.pack(fill="x", pady=px(0, widgets.GAP))
        saving.body.columnconfigure(0, weight=1)
        self.output_folder = tk.StringVar()
        folder = ttk.Entry(saving.body, textvariable=self.output_folder)
        folder.grid(row=0, column=0, sticky="ew")
        browse = ttk.Button(saving.body, text=t("Browse…"), command=self._pick_output_folder)
        browse.grid(row=0, column=1, padx=px(8, 0), sticky="ns")
        self.form_controls += [folder, browse]
        self._developer_notes = [widgets.Words(page, textvariable=self.mode_info, style="Page.Muted.TLabel")]
        if self.developer:
            for note in self._developer_notes:
                note.pack(fill="x", pady=px(0, 8))


    def _setting(self, row: widgets.Flow, label: str, hint: str, make: Callable) -> ttk.Widget:
        return widgets.field(row, label, make, hint)

    def _entry_setting(self, row: widgets.Flow, label: str, hint: str, variable: tk.Variable, name: str | None = None) -> ttk.Entry:
        control = self._setting(row, label, hint, lambda cell: ttk.Entry(cell, textvariable=variable, width=12))
        self.form_controls.append(control)
        if name:
            self._setting_controls[name] = control
        return control

    def _describe_more(self) -> None:
        """What the folded settings are, in one line (MEM reads only two of them)."""
        seg = t("yes") if self.seg.get() else t("no")
        if self.mode.get() == "MEM":
            self.more_line.set(t("min. length {length}, SEG filter: {seg}", length=self.min_length.get(), seg=seg))
        else:
            self.more_line.set(t("min. length {length}, min. score {score}, mismatches {mismatches}, E-value {evalue}, "
                                 "SEG filter: {seg}", length=self.min_length.get(), score=self.min_score.get(),
                                 mismatches=self.mismatches.get(), evalue=self.evalue.get(), seg=seg))

    def _show_fold(self, unfold: bool = False) -> None:
        self.more_button.configure(text=" " + (t("Fewer settings") if unfold else t("More settings")),
                                   image=theme.icon(self.root, "up" if unfold else "down", "soft_text", 14))
        if unfold:
            self._more_words.pack_forget()
            self.more_settings.pack(fill="x", pady=px(8, 0))
        else:
            self.more_settings.pack_forget()
            self._more_words.pack(side="left", fill="x", expand=True, padx=px(12, 0))

    def _fold_settings(self) -> None:
        with smooth.held(self.run_page):
            self._show_fold(not self.more_settings.winfo_manager())

    def _sample_files(self, event) -> str:
        """The full paths of the sample under the mouse: the table shows the names only."""
        row = self.samples_tree.identify_row(event.y) if event is not None else ""
        samples = self._all_samples()
        if not row or int(row) >= len(samples):
            return ""
        return "\n".join(path for path in samples[int(row)] if path)

    def _sample_size(self, sample: tuple[str, str | None]) -> str:
        """The size of a sample's files (asked once per file)."""
        from metapool.gui.debug_window import size_text
        total = 0
        for path in (path for path in sample if path):
            if path not in self._sample_sizes:
                try:
                    self._sample_sizes[path] = selected_path(path).stat().st_size
                except (OSError, ValueError):
                    self._sample_sizes[path] = None
            size = self._sample_sizes[path]
            if size is None:
                return "—"
            total += size
        return size_text(total)

    def _build_setup(self) -> None:
        page = self.setup_tab.inside
        method = widgets.Block(page, t("Analysis method"), help=t(
            "By parts — MetaPool searches every part of the database and merges the answers "
            "(MEM and Greedy); memory for one part is enough. Whole index — plain Kaiju over "
            "one index; memory for the whole index is needed. The database must suit the "
            "method (its description methods.json); unsuitable ones are grey in the catalogue."))
        method.pack(fill="x", pady=px(0, widgets.GAP))
        self.method_box = widgets.segments(method.body, self.method, [(t(title), t(title)) for title in METHOD_LABELS])
        self.method_box.pack(anchor="w")
        self.form_controls += self.method_box.buttons

        data = widgets.Block(page, t("Database"))
        data.pack(fill="x", pady=px(0, widgets.GAP))
        for text, action in ((t("Database catalogue…"), self._choose_installed_database),
                             (t("Install tiny example"), self._demo_dialog),
                             (t("Build database…"), self._build_database_dialog)):
            button = data.tool(text, action)
            self.linux_controls.append(button)
            if action == self._build_database_dialog:
                self.build_database_button = button
        row = ttk.Frame(data.body)
        row.pack(fill="x")
        row.columnconfigure(0, weight=1)
        self.database_entry = ttk.Entry(row, textvariable=self.database)
        self.database_entry.grid(row=0, column=0, sticky="ew")
        browse = ttk.Button(row, text=t("Browse…"), command=self._pick_database)
        browse.grid(row=0, column=1, padx=px(8, 0), sticky="ns")
        self.linux_controls += [self.database_entry, browse]
        widgets.Words(data.body, textvariable=self.database_info, style="Muted.TLabel").pack(fill="x", pady=px(8, 0))

        engine = widgets.Block(page, t("Kaiju build"))
        engine.pack(fill="x", pady=px(0, widgets.GAP))
        row = ttk.Frame(engine.body)
        row.pack(fill="x")
        row.columnconfigure(0, weight=1)
        self.engine_box = ttk.Combobox(row, textvariable=self.engine, state="readonly")
        self.engine_box.grid(row=0, column=0, sticky="ew")
        self.engine_box.bind("<<ComboboxSelected>>", lambda _: self._describe_engine())
        inspect = ttk.Button(row, text=t("Check build"), command=self.inspect_selected_engine)
        inspect.grid(row=0, column=1, padx=px(8, 0), sticky="ns")
        self.linux_controls += [self.engine_box, inspect]
        widgets.Words(engine.body, textvariable=self.engine_info, style="Muted.TLabel").pack(fill="x", pady=px(8, 0))
        widgets.Words(engine.body, textvariable=self.capabilities_info, style="Muted.TLabel").pack(fill="x")

        environment = widgets.Block(page, t("Compute environment"))
        environment.pack(fill="x", pady=px(0, widgets.GAP))
        choices = [(t("Connect Linux (WSL)"), self.connect_wsl), (t("Linux version…"), self._choose_worker_version)]
        if not native.HERE:
            choices.append((t("Check WSL"), self.inspect_wsl))
        for title, callback in choices:
            button = environment.tool(title, callback)
            self.linux_controls.append(button)
            if callback == self.inspect_wsl:
                self.wsl_button = button
        widgets.Words(environment.body, textvariable=self.wsl_info).pack(fill="x")

    def _build_history(self) -> None:
        jobs = widgets.Block(self.history_tab, t("Jobs"), help=t("Resuming uses the job's pinned reads, database and engine."), padding=0)
        jobs.pack(fill="both", expand=True, pady=px(0, widgets.GAP))
        jobs.tool(t("Refresh"), self.request_history)
        # what analyses leave on the Linux disk; failed runs and old versions' analyses deleted
        jobs.tool(t("Debug…"), self.open_debug)
        jobs.body.columnconfigure(0, weight=1)
        jobs.body.rowconfigure(0, weight=1)     # a low window shortens the table, never the buttons
        frame, self.history_tree = widgets.table(jobs.body, (
            ("started", t("Started"), 110, "w", False), ("mode", t("Mode"), 190, "w", True),
            ("samples", t("Samples"), 70, "center", False), ("state", t("State"), 190, "w", True),
            ("parts", t("Parts"), 60, "center", False), ("run", t("Job"), 230, "w", True)), height=14, edge=False, spare={"run": 190})
        frame.grid(row=0, column=0, sticky="nsew")
        self.history_tree.bind("<<TreeviewSelect>>", lambda _: self._history_selection())
        foot = ttk.Frame(jobs.body, padding=px(14, 9, 14, 12))
        ttk.Frame(jobs.body, style="Line.TFrame", height=1).grid(row=1, column=0, sticky="ew")
        foot.grid(row=2, column=0, sticky="ew")
        self.history_info = tk.StringVar(value=t("Select a job in the list."))
        widgets.Words(foot, textvariable=self.history_info, style="Muted.TLabel").pack(fill="x", pady=px(0, 9))
        controls = widgets.Flow(foot)
        controls.pack(fill="x")
        self.show_button = controls.add(ttk.Button(controls, text=t("Show result"), command=self.show_selected_result,
                                                   state="disabled", style="Accent.TButton"))
        self.resume_button = controls.add(ttk.Button(controls, text=t("Resume"), command=self.resume, state="disabled"))
        controls.add(ttk.Button(controls, text=t("Job folder"), command=self._open_selected_run))

    def _build_result(self) -> None:
        page = self.result_tab
        page.columnconfigure(0, weight=1)
        page.rowconfigure(1, weight=1)
        # What is open, in one line (the whole of it is in the «?»), and its main numbers.
        opened = widgets.Block(page, t("Result"), help=self.result_info)
        opened.grid(row=0, column=0, sticky="ew", pady=px(0, widgets.GAP))
        self.krona_button = opened.tool("Krona", self._open_krona, state="disabled")
        self.html_button = opened.tool(t("HTML report"), self._open_html, state="disabled")
        # compare finished samples, with or without controls (e.g. fish against water)
        self.control_compare_button = opened.tool(t("Compare samples…"), self._compare_dialog)
        self.export_button = opened.tool(t("Export") + "  ▾", lambda: widgets.drop(self.export_button, self.export_menu),
                                         state="disabled")
        self.export_menu = widgets.menu(self.root)
        for kind in (t("Reads (TSV)"), t("Reads (CSV)"), t("Taxa (TSV)"), *(t(kind) for kind in RANK_EXPORTS),
                     t(BATCH_EXPORT)):
            self.export_menu.add_command(label=kind, command=lambda kind=kind: (self.export_kind.set(kind), self.export()))
        self.more_menu_button = opened.tool(t("More") + "  ▾", lambda: widgets.drop(self.more_menu_button, self.more_menu))
        self.more_menu = widgets.menu(self.root)
        self.folder_button = widgets.MenuEntry(self.more_menu, t("Open result folder"), self._open_result_folder,
                                               state="disabled")
        # this result against another Kaiju output (e.g. a monolithic run).
        self.compare_button = widgets.MenuEntry(self.more_menu, t("Compare with kaiju.out…"), self.compare_with_kaiju_out)
        self.save_folder_button = opened.tool(t("Save results folder…"), self.save_results_folder, gap=14, state="disabled")
        self.save_folder_button.configure(style="Head.Accent.TButton")
        self.result_line = tk.StringVar(value=self.result_info.get())
        widgets.Words(opened.body, textvariable=self.result_line, style="Muted.TLabel").pack(fill="x")
        self.numbers, self._numbers = widgets.numbers(opened.body, ("samples", "objects", "classified", "taxa"))

        shown = widgets.Block(page, padding=0)
        shown.grid(row=1, column=0, sticky="nsew", pady=px(0, widgets.GAP))
        self.result_parts = smooth.Pages(shown.body)
        self.result_parts.pack(fill="both", expand=True)
        self.taxa_tab, self.groups_tab, self.objects_tab = (ttk.Frame(self.result_parts) for _ in range(3))
        self.result_part = tk.StringVar(value="taxa")
        parts = (("taxa", t("Taxa"), self.taxa_tab), ("groups", t("Organism groups"), self.groups_tab),
                 ("reads", t("Reads / pairs"), self.objects_tab))
        for _, title, tab in parts:
            self.result_parts.add(tab, text=title)
        pages = {key: tab for key, _, tab in parts}
        widgets.tabs(shown.head, self.result_part, [(key, title) for key, title, _ in parts],
                     lambda: self.result_parts.select(pages[self.result_part.get()])).pack(side="left", fill="y")
        self.sample_info = tk.StringVar(value=t("Single-sample result."))
        self.result_sample = tk.StringVar(value=t(ALL_SAMPLES))
        widgets.Help(shown.head, self.sample_info, ground="Head.").pack(side="right", padx=px(4, 0))
        self.sample_box = ttk.Combobox(shown.head, textvariable=self.result_sample, state="disabled", width=22,
                                       style="Head.TCombobox", values=(t(ALL_SAMPLES),))
        self.sample_box.pack(side="right")
        self.sample_box.bind("<<ComboboxSelected>>", lambda _: self._select_result_sample())
        ttk.Label(shown.head, text=t("Sample:"), style="Head.TLabel").pack(side="right", padx=px(16, 6))
        self._build_groups()
        self._build_taxa()

        tab = self.objects_tab
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(0, weight=1)
        frame, self.result_tree = widgets.table(tab, (
            ("id", t("Object ID"), 126, "w", False), ("taxon", t("Taxon"), 230, "w", True), ("taxid", "Taxid", 66, "e", False),
            ("metric", t("Length / score"), 80, "e", False),
            ("name1", t("R1 name"), 150, "w", True), ("name2", t("R2 name"), 150, "w", True)), height=12, edge=False,
            spare={"id": 126})
        frame.grid(row=0, column=0, sticky="nsew")
        ttk.Frame(tab, style="Line.TFrame", height=1).grid(row=1, column=0, sticky="ew")
        widgets.Words(tab, text=t("First {count} rows shown; the full table is in the export and the results "
                                  "folder. “Unclassified” has no score.", count=PREVIEW_LIMIT),
                      style="Muted.TLabel").grid(row=2, column=0, sticky="ew", padx=px(14), pady=px(9))

    def _build_taxa(self) -> None:
        tab = self.taxa_tab
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(3, weight=1)       # a low window shortens the table, never the paging
        filters = widgets.Flow(tab, gap=20)
        filters.grid(row=0, column=0, sticky="ew", padx=px(14), pady=px(10, 6))
        level = ttk.Frame(filters)
        ttk.Label(level, text=t("Level:")).pack(side="left", padx=px(0, 6))
        self.taxa_rank = tk.StringVar(value=t(TAXA_LEVELS[0][1]))
        self.taxa_rank_box = ttk.Combobox(level, textvariable=self.taxa_rank, state="readonly", width=20,
                                          values=[t(label) for _, label in TAXA_LEVELS])
        self.taxa_rank_box.pack(side="left")
        self.taxa_rank_box.bind("<<ComboboxSelected>>", lambda _: self._taxa_reset())
        filters.add(level)
        find = ttk.Frame(filters)
        ttk.Label(find, text=t("Search:")).pack(side="left")
        widgets.Help(find, t("By name, lineage or taxid.")).pack(side="left", padx=px(2, 4))
        self.taxa_search = tk.StringVar()
        search = ttk.Entry(find, textvariable=self.taxa_search, width=22)
        search.pack(side="left")
        search.bind("<Return>", lambda _: self._taxa_reset())
        ttk.Button(find, text=t("Find"), command=self._taxa_reset).pack(side="left", padx=px(6), fill="y")
        ttk.Button(find, text=t("Reset"), command=lambda: (self.taxa_search.set(""), self._taxa_reset())).pack(side="left", fill="y")
        filters.add(find)
        options = self._taxa_options = widgets.Flow(tab, gap=20, line_gap=0)
        options.grid(row=1, column=0, sticky="ew", padx=px(14), pady=px(0, 8))
        self.taxa_expand_viruses = tk.BooleanVar(value=False)
        self.taxa_expand_check = options.add(ttk.Checkbutton(
            options, text=t("Viruses as separate taxa (like kaiju2table -e)"), variable=self.taxa_expand_viruses,
            command=self._taxa_reset))
        self.taxa_classified_only = tk.BooleanVar(value=False)
        self.taxa_before_cleaning = tk.BooleanVar(value=False)
        # The two shares other than «of all MetaPool input reads» exclude each other.
        options.add(ttk.Checkbutton(options, text=t("Share of classified only (like -u)"), variable=self.taxa_classified_only,
                                    command=lambda: (self.taxa_before_cleaning.set(False), self._taxa_page(0))))
        self.taxa_before_check = options.add(ttk.Checkbutton(
            options, text=t("Share of all reads before cleaning (MetaCleaner)"), variable=self.taxa_before_cleaning,
            command=lambda: (self.taxa_classified_only.set(False), self._taxa_page(0)), state="disabled"))
        ttk.Frame(tab, style="Line.TFrame", height=1).grid(row=2, column=0, sticky="ew")
        frame, self.taxa_tree = self._taxa_table(tab, height=11)
        for column, key in TAXA_SORT.items():
            self.taxa_tree.heading(column, command=lambda key=key: self._taxa_sort_by(key))
        frame.grid(row=3, column=0, sticky="nsew")
        self.taxa_tree.bind("<<TreeviewSelect>>", lambda _: self._taxa_selected())
        self._taxa_sort, self._taxa_descending, self._taxa_searched = "objects", True, ""
        self._taxa_offset = self._taxa_total = 0
        self._taxa_has_ranks = False
        ttk.Frame(tab, style="Line.TFrame", height=1).grid(row=4, column=0, sticky="ew")
        foot = ttk.Frame(tab, padding=px(14, 8, 14, 10))
        foot.grid(row=5, column=0, sticky="ew")
        foot.columnconfigure(0, weight=1)
        # the lineage of the chosen row in full — the column shows as much as it has room for.
        self.taxa_lineage, self.taxa_footer = tk.StringVar(value=""), tk.StringVar(value="")
        for row, text in enumerate((self.taxa_lineage, self.taxa_footer)):
            line = widgets.Words(foot, textvariable=text, style="Muted.TLabel")
            line.grid(row=row, column=0, sticky="ew", pady=px(0, 6))
            text.trace_add("write", lambda *_, line=line, text=text: line.grid() if text.get() else line.grid_remove())
            line.grid_remove()
        paging = ttk.Frame(foot)
        paging.grid(row=2, column=0, sticky="ew")
        self.previous_page = ttk.Button(paging, text=t("← Back"), command=lambda: self._taxa_page(-100), state="disabled",
                                        style="Small.TButton")
        self.previous_page.pack(side="left")
        self.next_page = ttk.Button(paging, text=t("Next →"), command=lambda: self._taxa_page(100), state="disabled",
                                    style="Small.TButton")
        self.next_page.pack(side="left", padx=px(6, 12))
        self.taxa_page_info = tk.StringVar(value=t("Taxa appear when the analysis has completed."))
        ttk.Label(paging, textvariable=self.taxa_page_info, style="Muted.TLabel").pack(side="left")
        widgets.Help(paging, t("Share of all input reads / pairs (or of classified ones, if ticked). It "
                               "is a share of reads, not of cells. A pair counts as one object. Click a "
                               "column header to sort.")).pack(side="left", padx=px(4, 0))

    @staticmethod
    def _taxa_table(tab: ttk.Frame, *, height: int) -> tuple[ttk.Frame, ttk.Treeview]:
        """Beside a name its share as a bar, against the largest of the list. In a small window the names have the room of
        the lineage, which stands under the table for the chosen row."""
        return widgets.table(tab, (
            ("name", t("Scientific name"), 380, "w", True), ("percent", t("Share"), 62, "e", False), ("objects", t("Objects"), 80, "e", False),
            ("rank", t("Rank"), 78, "w", False), ("taxid", "Taxid", 66, "e", False), ("path", t("Lineage"), 200, "w", True)),
            height=height, edge=False, bars=True, spare={"path": 150})

    @staticmethod
    def _add_taxa(tree: ttk.Treeview, rows: list[dict], total: int, top: int) -> None:
        for row in rows:
            tree.insert("", "end", text=row["name"], image=theme.bar(tree, row["objects"], top), values=(
                i18n.percent(100 * row["objects"] / total, 3), i18n.number(row["objects"]), row["rank"], row["taxid"], row["path"]))
        theme.stripe(tree)

    def _show_numbers(self, record: dict | None) -> None:
        """The main numbers of what is shown: samples, reads, the classified share, taxa."""
        if not record or "objects" not in record:
            self.numbers.pack_forget()
            return
        from metapool.results.report import search_taxa
        objects, entries = record["objects"], self._batch_entries
        spec = record.get("spec") or {}
        number = i18n.number(objects)
        taxa = "—"
        if record.get("report_path"):
            total = search_taxa(record["report_path"], rank="final", search="", sort="objects", descending=True,
                                offset=0, limit=1, expand_viruses=False)[1]
            taxa = i18n.number(total)
        one = self.result_sample.get() != t(ALL_SAMPLES)
        for key, value, label in (
                ("samples", (f"1 / {len(entries)}" if one else str(len(entries))) if entries else "1", t("Samples")),
                ("objects", number, t("Reads / pairs") if "input1" not in spec else
                 t("Read pairs") if spec.get("input2") else t("Reads")),
                ("classified", i18n.percent(100 * record.get("classified", 0) / objects, 1) if objects else "—", t("Classified")),
                ("taxa", taxa, t("Taxa"))):
            self._numbers[key][0].set(value)
            self._numbers[key][1].set(label)
        self.numbers.pack(anchor="w", pady=px(10, 0))

    def inspect_wsl(self) -> None:
        """Inventory only: never install a distro or silently choose one."""
        self.status.set(t("Checking WSL and installed Linux distributions…"))
        def action() -> dict:
            from metapool.platform.wsl import probe_wsl
            from metapool.runtime.store import atomic_json
            snapshot = probe_wsl(timeout=5).to_dict()
            atomic_json(self.project_root / "work" / "wsl-readiness.json", snapshot)
            return snapshot
        self._background(action, "wsl_readiness")

    def connect_wsl(self, config_path: str | Path | None = None, *, persist: bool = False) -> None:
        if self.busy:
            return
        self._wsl_required = True
        self.status.set(t("Connecting to Linux…") if native.HERE else
                        t("Linux is starting. Samples and settings can be filled in meanwhile."))
        selected = io_path(config_path) if config_path is not None else self._worker_config_path
        def action():
            from metapool.platform.wsl_client import WslJobController, load_worker_config
            if not selected.is_file():
                raise ValueError(not_installed_text())
            config = load_worker_config(selected)
            previous = self._wsl_controller
            reuse = (previous is not None and previous.config == config and previous._transport is not None
                     and previous._transport.error is None and not previous._transport._closing)
            client = previous if reuse else WslJobController(
                self.project_root, on_progress=self._progress, config_path=selected,
                on_package_progress=lambda event: self._send("package_progress", event))
            try:
                catalog = client.catalog()
                client.refresh_runs()
                if previous is not None and previous is not client:
                    previous.close()
                if persist:         # the next start takes it: only once this window has it
                    from metapool.platform.wsl_installation import activate_worker_config
                    activate_worker_config(self.project_root, selected)
                self._worker_config_path = selected
                # what killed windows left half-made; gigabytes, perhaps on another drive: nobody waits for it
                threading.Thread(target=client.clear_unfinished, name="unfinished-copies", daemon=True).start()
                return client, catalog
            except Exception:
                if client is not self._wsl_controller:
                    client.close()
                raise
        self._background(action, "wsl_connected", scope="connect")

    def _choose_worker_version(self) -> None:
        if self.busy:
            return
        try:
            from metapool.platform.wsl_installation import list_worker_configs
            choices = list_worker_configs(self.project_root)
        except Exception as error:
            messagebox.showerror(t("Linux versions"), readable_error(error), parent=self.root)
            return
        dialog = smooth.dialog(self.root, t("Choose a saved Linux runtime"))
        frame = ttk.Frame(dialog, padding=px(18))
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=t("Each runtime has its own database catalogue and job history. Switching keeps "
                                "the previous runtime; its identity and start-up are checked first."), wraplength=px(760)).pack(anchor="w", pady=px(0, 8))
        table, tree = widgets.table(frame, (("distro", t("Distribution"), 230, "w", False),
                                            ("root", t("Runtime version / folder"), 490, "w", True)), height=8)
        table.pack(fill="both", expand=True)
        for position, choice in enumerate(choices):
            config = choice["config"]
            system = config["distribution"]
            tree.insert("", "end", iid=str(position), values=(
                native.system_name() if native.is_native(system) else system, config["linux_root"]))
        def select():
            rows = tree.selection()
            if self.busy:       # begun in the main window while this dialog was open
                messagebox.showinfo(t("Linux versions"), t("Wait until the current action ends."), parent=dialog)
            elif rows:
                path = choices[int(rows[0])]["path"]
                dialog.destroy()
                self.connect_wsl(path, persist=True)
        ttk.Button(frame, text=t("Connect selected version"), command=select, style="Accent.TButton").pack(
            anchor="e", pady=px(12, 0))

    def _refresh_setup_summary(self) -> None:
        database, engine = self.database.get().strip(), self.engine.get().strip()
        # Linux catalogue entries are POSIX paths; show the database folder name.
        name = database.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] if database else t("not selected")
        self.setup_summary.set(t("Database: {db}, build: {engine}", db=name, engine=engine or t("not selected")))
        self.selected_database_name.set(name)
        self.selected_engine_text.set(t("Kaiju build: {engine}", engine=engine or t("not selected")))
        known, words, warning = self._database_memory(), [self.method.get()], ""
        data = self._wsl_catalog.get("databases", {}).get(self.database.get()) if self.using_wsl else None
        if data:
            words.append(t("parts: {count}", count=len(data["parts"])))
            warning = self._method_mismatch(data) or self._auto_error or ""
        if known and known[0] >= 52:        # below 0.1 GiB (the tiny example) it says nothing
            words.append(t("one part needs ≈ {need} GiB of memory", need=i18n.number(known[0] / 1024, 1)))
        self.database_line.set(", ".join(words) if database else t("The list of databases appears when Linux is connected.")
                               if self._connecting and not self.using_wsl else t("Choose a database: “Change…”."))
        self.database_warning.set(warning)
        if warning:
            self._database_warning_line.pack(fill="x", pady=px(4, 0))
        else:
            self._database_warning_line.pack_forget()

    def _change_language(self) -> None:
        code = {name: key for key, name in i18n.LANGUAGES.items()}.get(self.language_choice.get())
        # Against the saved choice: picking the starting language again undoes a change.
        if code is None or code == i18n.load_preference(self.project_root):
            return
        i18n.save_preference(self.project_root, code)
        # Shown in the newly chosen language, so the user can read it.
        messagebox.showinfo("MetaPool", i18n.translate("The interface language changes after MetaPool is restarted.", code),
                            parent=self.root)

    def _runtime_label(self) -> str:
        """Short name of the selected Linux runtime, e.g. V9, from its root folder."""
        controller = self._wsl_controller
        root = str(getattr(controller, "config", {}).get("linux_root", "")) if controller else ""
        suffix = root.rsplit("-", 1)[-1] if "-runtime-" in root else ""
        return suffix.upper() if suffix.startswith("v") else t("selected")

    def _reset_backend_view(self) -> None:
        self._run_id = None
        self._verified_engines.clear()
        self._failed_engine_checks.clear()
        self.database.set("")
        self._clear_result(t("Choose reads and a database in the selected compute environment."))
        self.refresh_packages()
        self.refresh_history()
        choices = tuple(t(title) for title, mode in MODE_LABELS.items()
                        if mode != "greedy_replay" or not self.using_wsl or self.controller.supports_greedy_replay)
        self.execution_box.configure(values=choices)
        if self.execution.get() not in choices:
            self.execution.set(t("Single (monolithic) database"))
        self._auto_select()
        self._apply_build_policy()

    @property
    def auto_builds(self) -> bool:
        return self.using_wsl and not self.developer

    def _auto_select(self) -> None:
        """Pick the build and execution order from the database and the search mode."""
        self._choose_build()
        self._refresh_setup_summary()       # says why there is none

    def _choose_build(self) -> None:
        if not self.auto_builds:
            self._auto_error = None
            return
        data = self._wsl_catalog.get("databases", {}).get(self.database.get())
        if not data:
            self._auto_error = None
            return
        mismatch = self._method_mismatch(data)  # the database must suit the chosen method
        if mismatch:
            self._auto_error = mismatch  # shown under the database (_describe_database), not twice
            self.capabilities_info.set("")
            return
        try:
            build, execution = auto_build(self._wsl_catalog.get("engines", {}), len(data["parts"]),
                                          self.mode.get().lower(), self.controller.pinned_builds)
        except ValueError as error:
            self._auto_error = str(error)
            self.capabilities_info.set(self._auto_error)
            return
        except (KeyError, TypeError, AttributeError):
            return
        self._auto_error = None
        label = next(t(title) for title, mode in MODE_LABELS.items() if mode == execution)
        if self.engine.get() != build:
            self.engine.set(build)
        if self.execution.get() != label:
            self.execution.set(label)

    @staticmethod
    def _database_methods(data: dict) -> list[str]:
        from metapool.database.methods import methods_of
        return methods_of(data.get("methods"), len(data.get("parts", ())))

    def _method_mismatch(self, data: dict) -> str | None:
        """Why the selected database does not suit the chosen method (None: it does)."""
        method = method_for_label(self.method.get())
        methods = self._database_methods(data)
        if method is None or method in methods:
            return None
        parts = len(data.get("parts", ()))
        if method == "whole":
            reason = t("it has {parts} parts, and plain Kaiju searches one whole index only", parts=parts)
        elif parts == 1:
            reason = t("it has one part, which is searched as a whole index")
        else:
            reason = t("it has no protein records of its parts (built by an early version of MetaPool): build it again")
        other = [method_label(key) for key in methods]
        return t("Database “{db}” is not for the method “{method}”: {reason}.", db=data.get("db_id", "?"),
                 method=self.method.get(), reason=reason) + (
            " " + t("Choose the method “{other}” or another database.", other=other[0]) if other else "")

    def _apply_mode_fields(self) -> None:
        """MEM greys out the settings only Greedy reads."""
        greedy = self.mode.get() != "MEM"
        for name, control in getattr(self, "_setting_controls", {}).items():
            if name in GREEDY_ONLY and (not self._busy or self._connecting):
                control.state(["!disabled"] if greedy else ["disabled"])

    def _apply_build_policy(self) -> None:
        """Without developer mode the Linux build and execution order are read-only."""
        if self.auto_builds:
            self.engine_box.state(["disabled"])
            self.execution_box.state(["disabled"])
        # Chosen automatically in Linux: a system detail, not a user setting.
        for cell in getattr(self, "_execution_cells", []):
            self.more_settings.show(cell, not self.auto_builds)

    @property
    def using_wsl(self) -> bool:
        return self._wsl_controller is not None and self.controller is self._wsl_controller

    def refresh_packages(self) -> None:
        # Kaiju builds come from the connected Linux runtime only.
        builds = list(self._wsl_catalog.get("engines", {})) if self.using_wsl else []
        self.engine_box["values"] = builds
        if self.engine.get() not in builds:
            preferred = kaiju_pins.UPSTREAM_BUILD
            self.engine.set(preferred if preferred in builds else (builds[0] if builds else ""))
        self._auto_select()
        self._describe_engine()

    def _describe_engine(self) -> None:
        try:
            data = self._wsl_catalog["engines"][self.engine.get()] if self.using_wsl else None
            if data is None:
                raise KeyError("no connected Linux runtime")
            patch = t("ordinary upstream") if not data.get("patchset") else "patchset: " + data["patchset"]
            self.engine_info.set(f"Kaiju {data['upstream_version']}, {patch}, {data['platform']}, commit {data['upstream_commit'][:12]}")
            description = t("Chosen automatically from the database and the Kaiju mode. ") if self.auto_builds else ""
            description += t("Single-database MEM and Greedy. ")
            if data.get("patchset") == MEM_V2_PATCHSET:
                description += t("MEM v2 build: parts answer with match lengths only; match positions are "
                                 "requested only for the final matches; mpmem combines the answers. ")
            elif data.get("patchset") == MEM_SINGLE_PASS_PATCHSET:
                description += t("MEM v2 build, one pass per part: each part answers with match lengths and "
                                 "lists the places of its own longest matches in the same pass; mpmem keeps "
                                 "the parts that reach the best length. ")
            elif data.get("patchset") == MEM_IN_PLACE_PATCHSET:
                description += t("MEM v3 build: the answers of the one-pass MEM v2 build, with each part's "
                                 "index read in place from its file instead of copied into memory. ")
            elif data.get("patchset") == MEM_LAST_CHECKPOINT_PATCHSET:
                description += t("MEM v4 build: the answers of the MEM v3 build; it also finds the places of a protein "
                                 "that Kaiju's index leaves out. ")
            elif data.get("patchset") == "global-search-greedy-frontier-v3":
                description += (t("Greedy frontier v3 build: parts answer with match lengths only, and match "
                                  "locations are requested only for the final matches; general equivalence is "
                                  "not proven yet. "))
            elif data.get("patchset") == "global-search-greedy-frontier-v4":
                description += (t("Greedy frontier v4 build: the answers of the v3 build, given in several "
                                  "threads per database part; general equivalence is not proven yet. "))
            elif data.get("patchset") == "global-search-greedy-frontier-v5":
                description += (t("Greedy frontier v5 build: the answers of the v3 build, given in several "
                                  "threads per database part, with less work per part and the next part read "
                                  "in advance; general equivalence is not proven yet. "))
            elif data.get("patchset") == "global-search-greedy-frontier-v6":
                description += (t("Greedy frontier v6 build: the answers of the v5 build, with each part's "
                                  "index read in place from its file instead of copied into memory; general "
                                  "equivalence is not proven yet. "))
            elif data.get("patchset") == "global-search-greedy-frontier-v7":
                description += (t("Greedy frontier v7 build: the answers of the v6 build; it also finds the places of a "
                                  "protein that Kaiju's index leaves out; general equivalence is not proven yet. "))
            verified = self._verified_engines.get(self.engine.get())
            if self.engine.get() in self._failed_engine_checks:
                description += t("The last start-up check failed. Choose an available build explicitly.")
            elif verified:
                description += t("Start-up and command line checked; files are checked again before each analysis.")
            else:
                description += t("Package description only: start-up not checked yet.")
            self.capabilities_info.set(description)
        except (OSError, ValueError, KeyError, TypeError):
            self.engine_info.set(t("No build available: connect Linux (WSL)."))
            self.capabilities_info.set(t("Engine capabilities have not been determined yet."))
        self._describe_mode()

    def _describe_mode(self) -> None:
        chosen = mode_for_label(self.execution.get())
        if chosen == "mem_replay":
            self.mode_info.set(t("MEM over all parts (MEM v2): the parts answer with match lengths and mpmem "
                                 "combines them; every part is searched and the result is checked against plain "
                                 "Kaiju."))
        elif chosen == "greedy_replay":
            self.mode_info.set(t("Greedy frontier needs Greedy and a dedicated global-search-greedy-frontier "
                                 "build. Every object is searched against all parts; "
                                 "filters and settings are kept. Verified on small data only: that does not "
                                 "prove general equivalence or work within 8–16 GB."))
        else:
            self.mode_info.set(t("A single-database run needs one complete index. The build and all settings are pinned for the whole job."))

    def _database_memory(self) -> tuple[float, int] | None:
        """(MiB one part needs, number of parts) of the selected Linux database, if the catalogue says."""
        try:
            data = self._wsl_catalog["databases"][self.database.get()] if self.using_wsl else None
            need = float(data["part_memory_mb"])
            return (need, len(data["parts"])) if need > 0 else None
        except (AttributeError, KeyError, TypeError, ValueError):  # also a partly built window (tests)
            return None

    def _minimum_memory(self) -> float | None:
        """MiB below which the worker refuses the job: one part plus the merge beside it
        for MEM and Greedy over parts (catalogue minimum_memory_mb); one part
        for a monolithic job and for catalogues of older runtimes."""
        known = self._database_memory()
        if known is None:
            return None
        try:
            data = self._wsl_catalog["databases"][self.database.get()]
            if mode_for_label(self.execution.get()) in ("mem_replay", "greedy_replay"):
                return max(known[0], float(data["minimum_memory_mb"]))
        except (AttributeError, KeyError, TypeError, ValueError):
            pass
        return known[0]

    def _greedy_memory(self) -> float | None:
        """MiB Greedy over all parts needs for the selected Linux database (None: no such need;
        also when the runtime runs Greedy by levels, which loads parts like MEM)."""
        try:
            if "greedy_levels_v1" in self._wsl_controller._hello.get("capabilities", []):
                return None
            data = self._wsl_catalog["databases"][self.database.get()] if self.using_wsl else None
            need = float(data["all_parts_memory_mb"])
            return need if need > 0 else None
        except (AttributeError, KeyError, TypeError, ValueError):
            return None

    def _linux_memory(self) -> float | None:
        """MiB of memory the connected Linux (WSL) has, as its worker reports."""
        try:
            value = float(self._wsl_controller._hello["memory_total_mb"]) if self.using_wsl else None
            return value if value > 0 else None
        except (AttributeError, KeyError, TypeError, ValueError):
            return None

    def _parallel_parts(self, budget_mb: float, threads: int) -> int | None:
        known = self._database_memory()
        if known is None or (self.mode.get() != "MEM" and self._greedy_memory() is not None):
            return None
        from metapool.runtime.parallel_parts import parts_at_once
        return parts_at_once(budget_mb, known[0], threads, known[1])

    def _describe_memory(self) -> None:
        """Under the limit: what one part needs and how many MEM searches at once."""
        known = self._database_memory()
        try:
            budget = float(self.ram_gb.get().replace(",", ".")) * 1024
            threads = int(self.threads.get())
            if not math.isfinite(budget):  # «nan», «inf» are numbers for float()
                raise ValueError("not a number of GiB")
        except ValueError:
            budget, threads = None, 1
        minimum, warn = self._minimum_memory(), False
        if known is None or budget is None:
            self.memory_hint.set(t("At least one database part; see “Check readiness”."))
        elif budget < minimum:
            warn = True
            self.memory_hint.set(t("Too low: one part needs about {need} GiB.", need=i18n.number(minimum / 1024, 1)))
        elif self.mode.get() != "MEM":
            greedy, linux = self._greedy_memory(), self._linux_memory()
            if greedy is None:
                self.memory_hint.set(t("Part ≈ {need} GiB; Greedy searches {count} of {total} parts at once.",
                                       need=i18n.number(known[0] / 1024, 1), count=self._parallel_parts(budget, threads),
                                       total=known[1]))
            elif linux is not None and linux < greedy:
                warn = True
                figures = {"need": i18n.number(greedy / 1024), "linux": i18n.number(linux / 1024)}
                self.memory_hint.set(
                    t("Greedy keeps every part: ≈ {need} GiB, but this computer has {linux} GiB; use MEM.", **figures)
                    if native.HERE else
                    t("Greedy keeps every part: ≈ {need} GiB, but Linux has {linux} GiB; raise "
                      "the WSL memory (guide) or use MEM.", **figures))
            elif budget < greedy:
                warn = True
                self.memory_hint.set(t("Too low for Greedy: all {total} parts ≈ {need} GiB.", total=known[1],
                                       need=i18n.number(greedy / 1024)))
            else:
                self.memory_hint.set(t("Greedy keeps all {total} parts: ≈ {need} GiB.", total=known[1],
                                       need=i18n.number(greedy / 1024)))
        else:
            self.memory_hint.set(t("Part ≈ {need} GiB; MEM searches {count} of {total} parts at once.",
                                   need=i18n.number(known[0] / 1024, 1), count=self._parallel_parts(budget, threads),
                                   total=known[1]))
        # a limit above what Linux has never trips; Linux itself would stop Kaiju
        # (out of memory) without MetaPool's message about the limit.
        linux = self._linux_memory()
        greedy_said_it = self.mode.get() != "MEM" and (self._greedy_memory() or 0) > (linux or float("inf"))
        if budget is not None and known is not None and linux is not None and budget > linux and not greedy_said_it:
            warn = True
            size = i18n.number(linux / 1024)
            self.memory_hint.set(self.memory_hint.get() + " " + (
                t("The limit is above this computer's memory ({linux} GiB): lower it.", linux=size) if native.HERE else
                t("The limit is above the memory of Linux ({linux} GiB): lower the limit or give WSL more memory (guide).",
                  linux=size)))
        self.memory_line.configure(style="Warning.TLabel" if warn else "Muted.TLabel")

    def _describe_database(self) -> None:
        try:
            if self.using_wsl:
                data = self._wsl_catalog["databases"][self.database.get()]
            else:
                data = json.loads((selected_path(self.database.get()) / "database.json").read_text(encoding="utf-8"))
            state = t("ready according to its description") if data.get("ready") is True else t("preparation not finished")
            text = t("Database: {db}, parts: {parts}, {state}; files are checked before the run",
                     db=data["db_id"], parts=len(data["parts"]), state=state)
            methods = self._database_methods(data)
            if methods:
                text += "; " + t("method: {methods}", methods=", ".join(method_label(key) for key in methods))
            proteins = (data.get("methods") or {}).get("proteins")
            if proteins == "plain":
                text += "; " + t("proteins in the earlier format (scripts/convert_database.py converts them)")
            mismatch = self._method_mismatch(data)
            self.database_info.set(text + ("\n" + mismatch if mismatch else ""))
        except (OSError, ValueError, KeyError, TypeError):
            self.database_info.set(t("A prepared database folder with database.json is required; its contents are checked before the run."))

    def _pick_reads(self, variable: tk.StringVar) -> None:
        selected = filedialog.askopenfilename(parent=self.root, title=t("Choose a reads file"),
                                              filetypes=read_filetypes())
        if selected:
            variable.set(selected)

    def _all_samples(self) -> list[tuple[str, str | None]]:
        """Sample 1 (input1/input2) and the further samples, as the table shows them."""
        first = self.input1.get().strip()
        head = [(first, self.input2.get().strip() or None)] if first else []
        return head + list(getattr(self, "_batch_samples", []))

    def _set_samples(self, samples: list[tuple[str, str | None]]) -> None:
        listed = {path for sample in samples for path in sample if path}     # a file added again is measured again
        self._sample_sizes = {path: size for path, size in self._sample_sizes.items() if path in listed}
        # a name the user gave goes with its sample: a file added again is a new sample with its own name
        firsts = {first for first, _ in samples}
        self._sample_labels = {first: label for first, label in self._sample_labels.items() if first in firsts}
        self._batch_samples = list(samples[1:])
        self.input1.set(samples[0][0] if samples else "")
        self.input2.set((samples[0][1] or "") if samples else "")
        self._refresh_batch_samples()

    def _sample_label(self, first: str) -> str:
        return self._sample_labels.get(first) or Path(first).name

    def _rename_at_pointer(self, event) -> str | None:
        """A double-click on the name of a sample changes it."""
        tree = self.samples_tree
        if tree.identify_region(event.x, event.y) != "cell" or tree.identify_column(event.x) != "#2":
            return None
        row = tree.identify_row(event.y)
        if row:
            self._rename_sample(int(row))
        return "break"

    def _rename_selected(self, _event=None) -> None:
        chosen = self.samples_tree.selection()
        if chosen:
            self._rename_sample(int(chosen[0]))

    def _rename_sample(self, index: int) -> "ttk.Entry | None":
        """An entry over the name of sample `index` (0-based): Enter keeps what is typed, Escape does not, and so
        does leaving it. The name is what the tables, the charts and the list of analyses call the sample."""
        self._finish_rename(keep=True)                         # one at a time
        samples = self._all_samples()
        if self._busy and not self._connecting or not 0 <= index < len(samples):
            return None
        box = self.samples_tree.bbox(str(index), "label")
        if not box:                                            # the row is scrolled out of the table
            return None
        first = samples[index][0]
        entry = ttk.Entry(self.samples_tree)
        entry.insert(0, self._sample_label(first))
        entry.select_range(0, "end")
        entry.place(x=box[0], y=box[1], width=box[2], height=box[3])
        entry.focus_set()
        entry.bind("<Return>", self._confirm_rename)
        entry.bind("<Escape>", self._cancel_rename)
        entry.bind("<FocusOut>", self._confirm_rename)
        self._renaming = (entry, first)
        return entry

    def _confirm_rename(self, _event=None) -> None:
        self._finish_rename(keep=True)

    def _cancel_rename(self, _event=None) -> None:
        self._finish_rename(keep=False)

    def _finish_rename(self, keep: bool) -> None:
        if self._renaming is None:
            return
        (entry, first), self._renaming = self._renaming, None   # before the entry goes: its FocusOut comes back here
        text = entry.get()
        entry.destroy()
        if keep:
            self._set_sample_name(first, text)

    def _set_sample_name(self, first: str, text: str) -> None:
        """The name of the sample whose R1 is `first`. Blank, or the file's own name, is no name of its own.
        Two samples with one name are told apart when the analysis starts (unique_labels)."""
        name = " ".join(text.split())[:190]
        if name and name != Path(first).name:
            self._sample_labels[first] = name
        else:
            self._sample_labels.pop(first, None)
        self._refresh_batch_samples()

    def _add_batch_sample(self) -> None:
        """Sample 1 decides single or paired; every later sample follows it."""
        if not self.input1.get().strip():
            first = filedialog.askopenfilename(parent=self.root, title=t("Sample: R1 file or single-end reads"),
                                               filetypes=read_filetypes())
            if not first:
                return
            second = None
            if messagebox.askyesno(t("Paired reads"), t("Does this sample have a paired R2 file?"), parent=self.root):
                second = filedialog.askopenfilename(parent=self.root, title=t("Sample: paired R2 file"),
                                                    filetypes=read_filetypes())
                if not second:
                    return
            if second is not None and Path(second) == Path(first):
                messagebox.showerror(t("Samples"), t("R1 and R2 are the same file."), parent=self.root)
                return
            self._set_samples([(first, second)])
            return
        paired = bool(self.input2.get().strip())
        first = filedialog.askopenfilename(parent=self.root, title=t("Sample: R1 file") if paired else t("Sample: reads file"),
                                           filetypes=read_filetypes())
        if not first:
            return
        second = None
        if paired:
            second = filedialog.askopenfilename(parent=self.root, title=t("Sample: paired R2 file"),
                                                filetypes=read_filetypes())
            if not second:
                return
        chosen = [Path(path) for path in (first, second) if path]
        if len(set(chosen)) < len(chosen) or {Path(path) for sample in self._all_samples() for path in sample if path} & set(chosen):
            # The same file twice is a mistake that would still give a result.
            messagebox.showerror(t("Samples"), t("This file is already in the list, or was chosen as both R1 and R2."),
                                 parent=self.root)
            return
        self._batch_samples.append((first, second))
        self._refresh_batch_samples()

    def _add_folder_samples(self) -> None:
        """Every FASTA/FASTQ file of a folder; R1/R2 mates paired by their common name."""
        from metapool.gui.samples import pair_by_common_name, read_files
        from metapool.runtime.jobs import MAX_BATCH_SAMPLES
        folder = filedialog.askdirectory(parent=self.root, title=t("Folder with the samples' reads"), mustexist=True)
        if not folder:
            return
        pairs, singles, labels = pair_by_common_name(read_files(folder))
        if not pairs and not singles:
            messagebox.showinfo(t("Samples from a folder"), t("The folder has no FASTA or FASTQ files."), parent=self.root)
            return
        use_pairs = bool(pairs)
        if pairs and singles:
            use_pairs = messagebox.askyesno(
                t("Samples from a folder"),
                t("Found R1/R2 pairs: {pairs}, single files: {singles}. All samples of one analysis are of one "
                  "kind. Add the pairs? (“No” adds the single files.)", pairs=len(pairs), singles=len(singles)),
                parent=self.root)
        found = ([(str(r1), str(r2)) for r1, r2 in pairs] if use_pairs else [(str(path), None) for path, _ in singles])
        names = labels if use_pairs else [label for _, label in singles]
        current = self._all_samples()
        if current and (current[0][1] is not None) != use_pairs:
            messagebox.showerror(t("Samples from a folder"), t("The list already has samples of the "
                                                                        "other kind (single or paired). Clear "
                                                                        "the list or choose another folder."), parent=self.root)
            return
        known = {Path(path) for sample in current for path in sample if path}
        added = [(sample, name) for sample, name in zip(found, names) if not known & {Path(path) for path in sample if path}]
        if len(current) + len(added) > MAX_BATCH_SAMPLES:
            messagebox.showerror(t("Samples from a folder"), t("One analysis takes at most {limit} samples.", limit=MAX_BATCH_SAMPLES),
                                 parent=self.root)
            return
        for (first, _), name in added:
            self._sample_labels[first] = name
        self._set_samples(current + [sample for sample, _ in added])
        self.status.set(t("Samples added from the folder: {count}.", count=len(added)))

    def _add_metacleaner_samples(self) -> None:
        """Samples cleaned by MetaCleaner, one per folder of its results folder; ticked
        folders are added like «From folder», with MetaCleaner's label for each sample."""
        from metapool.cleaner import results_folder
        from metapool.cleaner.provenance import cleaning_folders
        folders = cleaning_folders(io_path(results_folder(self.project_root)))
        if not folders:
            messagebox.showinfo(t("From MetaCleaner"), t("There are no cleaned samples in the MetaCleaner folder yet: {path}",
                                                      path=str(public_path(results_folder(self.project_root)))),
                                parent=self.root)
            return
        dialog = smooth.dialog(self.root, t("Samples from MetaCleaner"), grab=True)
        frame = ttk.Frame(dialog, padding=px(18))
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=t("Tick the folders of cleaned samples (a click on a row ticks or unticks it)."),
                  wraplength=px(760)).pack(anchor="w")
        table, tree = widgets.table(frame, (
            ("tick", "✓", 34, "center", False), ("label", t("Name"), 170, "w", True), ("kind", t("Type"), 80, "w", False),
            ("host", t("Host"), 150, "w", True), ("records", t("Reads or pairs"), 120, "e", False),
            ("removed", t("Removed as host"), 150, "e", False), ("date", t("Date"), 140, "w", False)),
            height=min(14, max(4, len(folders))), selectmode="none")
        table.pack(fill="both", expand=True, pady=px(8, 0))
        ticked: set[str] = set()
        for index, item in enumerate(folders):
            share = item["removed"] / item["records"] if item["records"] else 0.0
            tree.insert("", "end", iid=str(index), values=(
                "☐", item["label"], t("paired") if item["paired"] else t("single"), item["host"],
                i18n.number(item["records"]), f"{i18n.number(item['removed'])} ({i18n.percent(100 * share, 2)})",
                item["finished"][:16].replace("T", " ")))

        def toggle(event) -> None:
            row = tree.identify_row(event.y)
            if not row:
                return
            if row in ticked:
                ticked.discard(row)
            else:
                ticked.add(row)
            tree.set(row, "tick", "☑" if row in ticked else "☐")
        tree.bind("<Button-1>", toggle)

        def tick_all() -> None:
            for row in tree.get_children():
                ticked.add(row)
                tree.set(row, "tick", "☑")

        def add() -> None:
            chosen = [folders[int(row)] for row in sorted(ticked, key=int)]
            if not chosen:
                return
            if len({item["paired"] for item in chosen}) > 1:
                messagebox.showerror(t("From MetaCleaner"), t("Samples of one analysis are of one type: tick "
                                                              "only single-end or only paired-end ones."), parent=dialog)
                return
            from metapool.runtime.jobs import MAX_BATCH_SAMPLES
            current = self._all_samples()
            paired = chosen[0]["paired"]
            if current and (current[0][1] is not None) != paired:
                messagebox.showerror(t("From MetaCleaner"), t("The list already has samples of the other type "
                                                              "(single-end or paired-end). Clear the list or "
                                                              "tick other folders."),
                                     parent=dialog)
                return
            known = {Path(r1) for r1, _ in current}
            shown = [[str(public_path(Path(path))) for path in item["files"]] for item in chosen]  # no \?\ prefix
            added = [((files[0], files[1] if paired else None), item["label"]) for item, files in zip(chosen, shown)
                     if Path(files[0]) not in known]
            if len(current) + len(added) > MAX_BATCH_SAMPLES:
                messagebox.showerror(t("From MetaCleaner"), t("One analysis takes at most {limit} samples.",
                                                           limit=MAX_BATCH_SAMPLES), parent=dialog)
                return
            for (first, _), label in added:
                self._sample_labels[first] = label
            dialog.destroy()
            self._set_samples(current + [sample for sample, _ in added])
            self.status.set(t("Samples added from MetaCleaner: {count}.", count=len(added)))

        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=px(10, 0))
        ttk.Button(buttons, text=t("Tick all"), command=tick_all).pack(side="left")
        ttk.Button(buttons, text=t("Add"), style="Accent.TButton", command=add).pack(side="right")
        ttk.Button(buttons, text=t("Cancel"), command=dialog.destroy).pack(side="right", padx=px(0, 8))
        self._metacleaner_dialog = {"dialog": dialog, "tree": tree, "toggle": toggle, "add": add, "ticked": ticked}

    def _remove_batch_sample(self) -> None:
        selected = {int(item) for item in self.samples_tree.selection()}
        self._set_samples([sample for index, sample in enumerate(self._all_samples()) if index not in selected])

    def _clear_batch_samples(self) -> None:
        self._set_samples([])

    def _refresh_batch_samples(self) -> None:
        if not hasattr(self, "_batch_samples"):
            return  # traces fire while the form is still being built
        self.samples_tree.delete(*self.samples_tree.get_children())
        samples = self._all_samples()
        for index, (first, second) in enumerate(samples):
            self.samples_tree.insert("", "end", iid=str(index), values=(
                index + 1, self._sample_label(first), Path(first).name, Path(second).name if second else "—",
                self._sample_size((first, second))))
        theme.stripe(self.samples_tree)
        count = len(samples)
        self.samples_tree.configure(height=min(8, max(4, count)))     # more than eight scroll
        self.samples_empty.see()
        self.batch_count.set("" if not count else t("Samples: {count}", count=count) + ", " + (
            t("pairs R1 + R2") if samples[0][1] else t("single files")))
        rename = " " + t("Double-click a name to change it.")
        self.batch_info.set(t("Add a sample or a folder of reads: FASTA or FASTQ (also .gz), single-end or R1+R2 pairs, "
                              "all of one kind.") if not count else
                            t("One sample. Add more to classify several samples in one pass over the database.") + rename
                            if count == 1 else
                            t("Samples in the batch: {count}. Each database part is searched once for all of "
                              "them; the answer for each read does not depend on the other samples.", count=count) + rename)

    def _save_run_folder(self, path: Path, run_id: str, spec: JobSpec, parent: Path, context: dict,
                         check: Callable[[], None] | None = None, complete: bool = False) -> Path:
        """Worker thread: the finished analysis folder plus its run log in parent.

        Uses only values captured before the run (never Tk variables). `check`: asked while the
        files are copied (an analysis in turns: Stop, and the floor of the Linux disk's drive).
        `complete`: every file of the results — a turn kept only in this folder.
        """
        from metapool import __version__
        from metapool.results.folder import save_results_folder
        from metapool.cleaner.provenance import trimmed_after
        from metapool.gui.run_log import resource_lines, trimming_lines
        if self.using_wsl:
            view = self.controller.result_view(path)
            root, summary = Path(view["results_root"]), view.get("summary") or {}
        else:
            root = Path(path).parent
            summary = json.loads((root / "summary.json").read_text(encoding="utf-8"))
        saved = Path(save_results_folder(root, parent, run_id, check_cancelled=check, complete=complete,
                                         claims=claims_of(self.project_root)))
        seconds = round(time.monotonic() - context["monotonic"])
        profile = spec.profile
        log = {"schema_version": 1, "metapool_version": __version__, "display_version": display_version(), "run_id": run_id,
               "started": context["started"], "finished": datetime.now().astimezone().isoformat(timespec="seconds"),
               "duration_seconds": seconds, "computation": context["computation"],
               "resumed": bool(context.get("resumed")),
               "engine_build": spec.engine_build_id, "database": str(spec.database_root), "execution_mode": spec.mode,
               "search": {"mode": profile.mode, "min_length": profile.min_length, "min_score": profile.min_score,
                          "mismatches": profile.mismatches, "max_evalue": profile.max_evalue,
                          "seg_filter": profile.seg_filter, "threads": profile.threads},
               "ram_limit_gib": round(spec.memory_budget_mb / 1024, 3),
               "parallel_parts": context.get("parallel_parts"), "samples": context["samples"],
               "objects": summary.get("objects"), "classified": summary.get("classified"),
               "unclassified": summary.get("unclassified"), "cleaning": context.get("cleaning"), "trimming": context.get("trimming")}
        resources = None
        try:  # time and memory per stage (results of older runtimes have none)
            resources = json.loads((root / "resources.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        if isinstance(resources, dict):
            log["resources"] = {key: resources.get(key) for key in
                                ("peak_mib", "peak_share_of_limit", "memory_measure", "system", "stages")}
        versions = {}
        if self.using_wsl and not native.HERE:  # Windows updates WSL by itself; the log says which one ran
            try:
                from metapool.platform.wsl import probe_wsl
                versions = probe_wsl(timeout=5).to_dict().get("versions") or {}
            except Exception:
                versions = {}
            log["wsl_versions"] = versions
        hours, rest = divmod(seconds, 3600)
        lines = [t("MetaPool {version} run log", version=display_version()), "",
                 t("Job: {value}", value=run_id),
                 t("Started: {value}", value=log["started"]), t("Finished: {value}", value=log["finished"]),
                 t("Duration: {value}", value=f"{hours}:{rest // 60:02d}:{rest % 60:02d}"),
                 *([t("The job was resumed after a stop; the duration counts from the resumption, the start is the first one.")]
                   if context.get("resumed") else []),
                 t("Computation: {value}", value=log["computation"]),
                 *([t("WSL: {value}", value="; ".join(f"{key} {value}" for key, value in versions.items()))]
                   if versions else []),
                 t("Kaiju build: {value}", value=spec.engine_build_id), t("Database: {value}", value=log["database"]),
                 t("Execution: {value}", value=spec.mode),
                 # MEM reads neither min. score, mismatches nor E-value (Greedy only)
                 (t("Search: {mode}, min. length {length}, min. score {score}, mismatches {mismatches}, E-value "
                    "{evalue}, SEG {seg}, threads {threads}", mode=profile.mode.upper(), length=profile.min_length,
                    score=profile.min_score, mismatches=profile.mismatches, evalue=profile.max_evalue,
                    seg=t("yes") if profile.seg_filter else t("no"), threads=profile.threads)
                  if profile.mode != "mem" else
                  t("Search: {mode}, min. length {length}, SEG {seg}, threads {threads}", mode=profile.mode.upper(),
                    length=profile.min_length, seg=t("yes") if profile.seg_filter else t("no"),
                    threads=profile.threads)),
                 t("Kaiju RAM limit: {value} GiB", value=log["ram_limit_gib"]),
                 *([t("Parts in memory at once: {value}", value=log["parallel_parts"])]
                   if log["parallel_parts"] else []),
                 t("Reads (objects): {objects}, classified: {classified}, unclassified: {unclassified}",
                   objects=log["objects"], classified=log["classified"], unclassified=log["unclassified"]),
                 *(resource_lines(resources, t) if isinstance(resources, dict) else []),
                 "", t("Samples:")]
        lines += [f"  {sample['number']:02d}  {sample['label']}  R1: {sample['r1']}" +
                  (f"  R2: {sample['r2']}" if sample["r2"] else "") for sample in context["samples"]]
        trimmed = trimming_lines(context.get("trimming"), context["samples"], t)
        cleaned = cleaning_lines(context.get("cleaning"), context["samples"], log["objects"], log["classified"])
        lines += cleaned + trimmed if trimmed_after(context.get("cleaning")) else trimmed + cleaned        # what was done first, first
        # "\n" is what Python turns into the system's own line end; "\r\n" became "\r\r\n" on Windows
        (saved / "run_log.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        # the last of all, whole or not at all: an analysis in turns takes it as the mark
        # that a turn was saved; renamed into place, and never over a log that is already there
        partial = saved / f".run_log.json.{secrets.token_hex(6)}"
        with partial.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(log, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.rename(partial, saved / "run_log.json")
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
        return saved

    def _pick_output_folder(self) -> None:
        selected = filedialog.askdirectory(parent=self.root, title=t("Where to save the analysis results"), mustexist=True)
        if selected:
            self.output_folder.set(selected)


    def _pick_database(self) -> None:
        if self.using_wsl:
            self._choose_installed_database()
            return
        selected = filedialog.askdirectory(parent=self.root, title=t("Choose a prepared database folder"))
        if selected:
            self.database.set(selected)
            self._describe_database()

    @staticmethod
    def _whole(label: str, variable: tk.StringVar, minimum: int) -> int:
        """What stands in a field as a whole number; a wrong one is named by the label of its field."""
        try:
            number = int(variable.get())
        except ValueError as error:
            raise ValueError(t("“{label}”: enter a whole number of at least {minimum}.",
                               label=label, minimum=minimum)) from error
        if number < minimum:
            raise ValueError(t("“{label}”: the number must be at least {minimum}.", label=label, minimum=minimum))
        return number

    def _memory_limit(self) -> float:
        """Kaiju's memory limit as it stands in its field, GiB."""
        try:
            ram = float(self.ram_gb.get().replace(",", "."))
        except ValueError as error:
            raise ValueError(t("“Kaiju memory limit”: enter a number of GiB, e.g. 4.")) from error
        if not math.isfinite(ram) or not (0.125 <= ram <= 1024):
            raise ValueError(t("“Kaiju memory limit”: allowed range is 0.125 to 1024 GiB."))
        return ram

    def _spec(self) -> JobSpec:
        if self._wsl_required and not self.using_wsl:
            raise ValueError(t("The Linux worker is not connected yet. Connect Linux (WSL)."))
        if self.auto_builds and self._auto_error:
            raise ValueError(self._auto_error)
        if not self.input1.get().strip() or not self.database.get().strip() or not self.engine.get():
            raise ValueError(t("Add a sample and choose a database and a Kaiju build."))
        integers = {}
        # MEM neither reads nor shows (grey) the Greedy-only settings; a stale value
        # there must not block a MEM job — the profile keeps Kaiju's defaults for them.
        greedy = self.mode.get() != "MEM"
        for label, key, variable, minimum in ((t("Min. length"), "min_length", self.min_length, 1),
                                              (t("Min. Greedy score"), "min_score", self.min_score, 1),
                                              (t("Mismatches"), "mismatches", self.mismatches, 0),
                                              (t("CPU threads"), "threads", self.threads, 1)):
            if greedy or key not in GREEDY_ONLY:
                integers[key] = self._whole(label, variable, minimum)
        evalue = KaijuProfile().max_evalue
        if greedy:
            try:
                evalue = float(self.evalue.get().replace(",", "."))
            except ValueError as error:
                raise ValueError(t("“Max. E-value”: enter a positive number, e.g. 0.01.")) from error
            if not math.isfinite(evalue) or evalue <= 0:
                raise ValueError(t("“Max. E-value”: a finite positive number is required; the filter cannot be switched off."))
        ram, all_parts = self._memory_limit(), self._greedy_memory()
        if all_parts is not None and self.mode.get() == "Greedy" and ram * 1024 < all_parts:
            raise ValueError(t("“Kaiju memory limit”: Greedy over all parts keeps them all in memory and needs "
                               "about {need} GiB. Raise the limit or use MEM.", need=i18n.number(all_parts / 1024)))
        minimum = self._minimum_memory()
        if minimum is not None and ram * 1024 < minimum:
            # The worker refuses it too; the window says so before anything is sent.
            raise ValueError(t("“Kaiju memory limit”: at least one database part is needed, about {need} GiB.",
                               need=i18n.number(minimum / 1024, 1)))
        profile = KaijuProfile(mode=self.mode.get().lower(), max_evalue=evalue,
                               seg_filter=self.seg.get(), **integers)
        execution = mode_for_label(self.execution.get())
        if execution is None:
            raise ValueError(t("Choose a supported execution."))
        if execution == "mem_replay" and profile.mode != "mem":
            raise ValueError(t("This replay supports MEM only. Greedy needs the frontier execution and a compatible Linux version."))
        if execution == "greedy_replay":
            if profile.mode != "greedy":
                raise ValueError(t("For Greedy frontier choose the Greedy mode. All settings are pinned for the whole job."))
            if self.using_wsl:
                if not self.controller.supports_greedy_replay:
                    raise ValueError(t("This Linux worker version does not support Greedy frontier yet. Choose a compatible version with “Linux version…”."))
                if self.engine.get() not in GREEDY_FRONTIER_BUILDS:
                    raise ValueError(t("For Greedy frontier choose the build {builds}. An ordinary build cannot replace it.",
                                       builds=t(" or ").join(GREEDY_FRONTIER_BUILDS)))
        paired = bool(self.input2.get().strip())
        samples = getattr(self, "_batch_samples", [])
        if any((second is not None) != paired for _, second in samples):
            raise ValueError(t("All samples of a batch must be of one kind: all single-end or all paired "
                               "(R1+R2). Clear the sample list and add them again."))
        files = Counter(selected_path(path) for sample in self._all_samples() for path in sample if path)
        if twice := next((path for path, count in files.items() if count > 1), None):       # it would be counted twice, or be its own mate
            raise ValueError(t("One file is given twice: {file}", file=twice))
        # Distinct names for the tables and Krona of a batch (two reads_1.fq.gz from
        # two folders must not give two identical columns).
        from metapool.gui.samples import unique_labels
        labels = (tuple(unique_labels([self._sample_label(first) for first, _ in self._all_samples()]))
                  if samples else ())
        return JobSpec(engine_build_id=self.engine.get(), database_root=self.database.get() if self.using_wsl else selected_path(self.database.get()),
                       input1=selected_path(self.input1.get()), input2=selected_path(self.input2.get()) if paired else None,
                       profile=profile, memory_budget_mb=int(ram * 1024), mode=execution,
                       extra_samples=tuple((selected_path(first), selected_path(second) if second else None)
                                           for first, second in samples),
                       sample_labels=labels)

    def _set_busy(self, active: bool, *, cancellable: bool = False) -> None:
        self._busy = active
        for controls, grey in ((self.form_controls, active and not self._connecting), (self.linux_controls, active)):
            for control in controls:
                if grey:
                    control.state(["disabled"])
                else:
                    control.state(["!disabled"])
                    if isinstance(control, ttk.Combobox):
                        control.configure(state="readonly")
        self.start_button.state(["disabled"] if active else ["!disabled"])
        self.cancel_button.state(["!disabled"] if active and cancellable else ["disabled"])
        self._apply_mode_fields()
        self.export_button.state(["disabled"] if active or self._view_result is None else ["!disabled"])
        self.resume_button.state(["disabled"])
        self._history_selection()
        if active:
            # busy is the worker thread's liveness, and that thread does not exist
            # yet; Show must not repoint the running job's result to another run.
            self.resume_button.state(["disabled"])
            self.show_button.state(["disabled"])
        if self.using_wsl:
            self.database_entry.state(["disabled"])
            if not self.controller.supports_database_build:
                self.build_database_button.state(["disabled"])
        if self._wsl_required and not self.using_wsl:
            self.start_button.state(["disabled"])
        self._apply_build_policy()
        if not active:
            self._busy_since = None
        self._refresh_setup_summary()       # it says when the databases are still on their way
        self._show_state()

    def _send(self, kind: str, payload: object) -> None:
        # Bounded backpressure retains completion/failure events; the GUI polls
        # every 100 ms even while Kaiju is active.
        self.events.put((kind, payload))

    def _progress(self, event: ProgressEvent) -> None:
        self._send("progress", event)

    def _background(self, action: Callable[[], object], kind: str, *, cancellable: bool = False, scope: str | None = None) -> None:
        if self.busy:
            return
        self._operation_scope, self._busy_since, self._failed = scope, time.monotonic(), False
        self.progress_text.set("")
        self.progress.configure(value=0, maximum=1)
        self._stop_requested.clear()        # before the buttons change: painting them lets a click or a closing in
        self._set_busy(True, cancellable=cancellable)
        def work() -> None:
            try:
                self._send(kind, action())
            except Exception as error:
                self._send("error", error)
            finally:
                self._send("idle", None)
        self._worker = threading.Thread(target=work, name="metapool-worker", daemon=False)
        self._worker.start()

    def start(self) -> None:
        try:
            spec = self._spec()
        except ValueError as error:
            messagebox.showerror(t("Check the settings"), str(error), parent=self.root)
            return
        if self.in_turns.get() and len(self._all_samples()) > 1:
            self._start_turns(spec)
            return
        self._clear_result(t("A new analysis is running; earlier results are available in the job history."))
        self.status.set(t("Checking reads, database and pinned build…"))
        self.progress.configure(value=0, maximum=1)
        self._run_id = None
        output = self.output_folder.get().strip()
        context = {"started": datetime.now().astimezone().isoformat(timespec="seconds"), "monotonic": time.monotonic(),
                   "parallel_parts": (self._parallel_parts(spec.memory_budget_mb, spec.profile.threads)
                                      if spec.mode == "mem_replay" else None),
                   "computation": (t("Linux (WSL), runtime {name}", name=self._runtime_label()) if self.using_wsl
                                   else "Windows"),
                   "samples": [{"number": number, "label": label, "r1": first, "r2": second}
                               for number, ((first, second), label) in enumerate(zip(
                                   self._all_samples(), spec.sample_labels or [self._sample_label(self.input1.get())]), 1)]}
        def action() -> Path:
            # samples cleaned by MetaCleaner or trimmed here (their record beside them, same SHA-256): the
            # run log says so, and the result shares can count against the reads before cleaning.
            from metapool.trim.provenance import samples_history
            context.update(samples_history(context["samples"]))
            run_id = self.controller.create(spec)
            self._send("run_id", run_id)
            self._remember_run(run_id, spec, output, context)  # «Resume» saves like this
            if self._stop_requested.is_set():
                raise ProcessCancelled(t("Stopped after preparation; the job can be resumed from the list."))
            path = self.controller.execute(run_id, cancel_event=self._stop_requested)
            if output:
                # The finished result is never put at risk by saving it elsewhere.
                try:
                    self._send("saved", self._save_run_folder(path, run_id, spec, Path(output), context))
                except Exception as error:
                    self._send("save_failed", error)
            return path
        self._background(action, "completed", cancellable=True, scope="analysis")

    def _turn_labels(self, spec: JobSpec) -> list[str]:
        return list(spec.sample_labels) or [self._sample_label(str(spec.input1))]

    def _start_turns(self, spec: JobSpec) -> None:
        """An analysis in turns (gui/turn_runner.py); first the plan, for the user to confirm."""
        from metapool.gui.turn_queue import TurnQueue
        from metapool.gui.turn_runner import windows_drive
        if not self.using_wsl:
            messagebox.showerror(t("Check the settings"), t("An analysis in turns runs in Linux (WSL). Connect Linux "
                                                            "first."), parent=self.root)
            return
        output = self.output_folder.get().strip()
        try:
            queue = TurnQueue.unfinished(self.project_root, spec, output)
            if queue is not None and queue.busy():      # another window runs it now
                messagebox.showerror(t("Analysis in turns"), i18n.runtime("Analysis is already owned by a running worker"),
                                     parent=self.root)
                return
            if queue is not None:
                answer = messagebox.askyesnocancel(t("Analysis in turns"), t(
                    "An analysis in turns of these samples with these settings has not finished: {done} of {total} "
                    "samples are done.\n\nYes: continue it where it stopped.\nNo: start it anew (its finished turns "
                    "stay in Jobs).", done=len(queue.done()), total=len(queue.samples)), parent=self.root)
                if answer is None:
                    return
                if answer:
                    self._run_turns(spec, output, queue)
                    return
                queue.abandon()
        except (OSError, JobError) as error:            # JobError: another window began to run it meanwhile
            messagebox.showerror(t("Analysis in turns"), readable_error(error), parent=self.root)
            return
        self._clear_result(t("A new analysis is running; earlier results are available in the job history."))
        self.status.set(t("Counting the reads of each sample to plan the turns…"))
        self.progress.configure(value=0, maximum=1)
        self._run_id = None
        drive = windows_drive(output)
        # with a folder chosen each turn is kept only there, the window's copy deleted
        self._background(lambda: (spec, output, self.controller.plan_turns(
            spec, output_drive=drive, window_copy="deleted" if output else "kept")),
                         "turns_planned", cancellable=True, scope="analysis")

    def _confirm_turns(self, spec: JobSpec, output: str, plan: dict) -> None:
        from metapool.gui.turn_queue import TurnQueue
        from metapool.gui.turn_runner import plan_text
        labels = self._turn_labels(spec)
        plan["moves"] = bool(output)    # the plan says so; Yes agrees to it
        if not plan["turns"]:
            messagebox.showerror(t("Analysis in turns"), plan_text(plan, labels, mode=spec.mode).rsplit("\n\n", 1)[0],
                                 parent=self.root)
            self.status.set(t("The analysis in turns was not started."))
            return
        if not messagebox.askyesno(t("Analysis in turns"), plan_text(plan, labels, mode=spec.mode), parent=self.root):
            self.status.set(t("The analysis in turns was not started."))
            return
        # the bytes counted for the plan: each turn's job must pin these
        samples = [{"r1": str(first), "r2": str(second) if second else None, "label": label,
                    "sha256": row.get("sha256")}
                   for (first, second), label, row in zip([(spec.input1, spec.input2)] + list(spec.extra_samples),
                                                          labels, plan["samples"])]
        try:
            queue = TurnQueue.create(self.project_root, spec, output, samples, moves=plan["moves"])
        except OSError as error:
            messagebox.showerror(t("Analysis in turns"), readable_error(error), parent=self.root)
            return
        self._run_turns(spec, output, queue)

    def _run_turns(self, spec: JobSpec, output: str, queue) -> None:
        from metapool.gui.turn_runner import TurnRunner
        labels = self._turn_labels(spec)
        samples = [(spec.input1, spec.input2)] + list(spec.extra_samples)
        # captured here: the turns run in the worker thread, which never reads Tk variables
        computation = t("Linux (WSL), runtime {name}", name=self._runtime_label())
        parallel = (self._parallel_parts(spec.memory_budget_mb, spec.profile.threads)
                    if spec.mode == "mem_replay" else None)

        def context(members: list[int]) -> dict:
            from metapool.trim.provenance import samples_history
            value = {"started": datetime.now().astimezone().isoformat(timespec="seconds"),
                     "monotonic": time.monotonic(), "parallel_parts": parallel, "computation": computation,
                     "samples": [{"number": number, "label": labels[member], "r1": str(samples[member][0]),
                                  "r2": str(samples[member][1]) if samples[member][1] else None}
                                 for number, member in enumerate(members, 1)]}
            return value | samples_history(value["samples"])

        self._clear_result(t("A new analysis is running; earlier results are available in the job history."))
        self.status.set(t("Analysis in turns: preparing the next turn…"))
        self._turn_note = None
        runner = TurnRunner(self.controller, queue, spec, labels=labels, output=output, save=self._save_run_folder,
                            remember=self._remember_run, send=self._send, stop=self._stop_requested, context=context)
        self._background(runner.run, "turns_done", cancellable=True, scope="analysis")

    def cancel(self) -> None:
        if self.busy:
            self._stop_requested.set()
            self.controller.cancel()
            self.cancel_button.state(["disabled"])
            self.status.set(t("Stopping the database build; an unfinished version will not be added.") if self._operation_scope == "database"
                            else t("Stopping after the current item…") if self._operation_scope == "debug"
                            else t("Stopping…") if self._operation_scope == "trim"
                            else t("Stopping; saving verified checkpoints…"))

    def preflight(self) -> None:
        try:
            spec = self._spec()
        except ValueError as error:
            messagebox.showerror(t("Check the settings"), str(error), parent=self.root)
            return
        self.status.set(t("Checking readiness…"))
        def action() -> dict:
            details = self.controller.preflight(spec)
            details["engine_inspection"] = self._inspect_build(spec.engine_build_id, spec.mode, spec.profile.mode)
            return details
        self._background(action, "preflight", cancellable=True)

    def _inspect_build(self, build_id: str, execution: str, search_mode: str) -> dict:
        try:
            return self._linux().inspect_build(build_id, execution, search_mode)
        except Exception as error:
            error.engine_inspection_build = build_id
            raise

    def inspect_selected_engine(self) -> None:
        build_id = self.engine.get()
        if not build_id:
            messagebox.showerror(t("Choose an engine"), t("Add or choose a separate Kaiju build."), parent=self.root)
            return
        execution = mode_for_label(self.execution.get()) or "monolithic"
        search_mode = self.mode.get().lower()
        self.status.set(t("Checking checksums, version and actual start-up of the selected build…"))
        self._background(lambda: self._inspect_build(build_id, execution, search_mode), "engine_inspection")

    def refresh_history(self) -> None:
        try:
            runs = self.controller.cached_runs if self.using_wsl else self.controller.list_runs()
            self._history = {record["run_id"]: record for record in runs}
            displayed = self._history.get(self._report.get("run_id"))
            if (self.using_wsl and self._view_result is not None and displayed
                    and displayed.get("result_available_locally") is False):
                # the job's own reason when it has one: a turn kept only in its saved folder names that
                # folder, and a released job has nothing in Linux to fetch again
                self._clear_result(readable_error(ValueError(str(displayed["error"]))) if displayed.get("error") else
                                   t("The local copy of the result is unavailable. Select the job and press “Resume” to fetch it again from Linux."))
            selected = self.history_tree.selection()
            self.history_tree.delete(*self.history_tree.get_children())
            for record in runs:
                run_id = record["run_id"]
                self.history_tree.insert("", "end", iid=run_id,
                                         values=(history_started(run_id), history_mode(record),
                                                 history_samples(record),
                                                 history_state_label(record, active=self.busy and run_id == self._run_id),
                                                 f"{record.get('completed_parts', 0)} / {record.get('total_parts', 0)}", run_id))
            theme.stripe(self.history_tree)
            if selected and selected[0] in self._history:
                self.history_tree.selection_set(selected[0])
            elif self._run_id in self._history:
                self.history_tree.selection_set(self._run_id)
            self._history_selection()
        except (OSError, ValueError, KeyError) as error:
            self.status.set(t("Could not read the jobs: ") + str(error))

    def request_history(self) -> None:
        if self.using_wsl:
            self._background(self.controller.refresh_runs, "history")
        else:
            self.refresh_history()

    def _selected_record(self) -> dict | None:
        selected = self.history_tree.selection()
        return self._history.get(selected[0]) if selected else None

    def _history_selection(self) -> None:
        record = self._selected_record()
        if record is None:
            self.resume_button.state(["disabled"])
            self.show_button.state(["disabled"])
            self.history_info.set(t("The list of jobs appears when Linux is connected.") if self._wsl_required and not self.using_wsl
                                  else t("Select a job in the list."))
            return
        state = record.get("state")
        resumable = record.get("can_resume", state in {"prepared", "failed", "cancelled"}) and not self.busy
        self.resume_button.state(["!disabled"] if resumable else ["disabled"])
        self.show_button.state(["!disabled"] if state == "completed" and (record.get("result_path") or self.using_wsl) and not self.busy else ["disabled"])
        error = record.get("error")
        info = f"{record['run_id']}: {t(STATE_LABELS.get(state, state))}"
        if record.get("saved_folder"):     # a turn kept only in its saved folder
            info += "; " + t("results kept only in {folder}", folder=record["saved_folder"])
        self.history_info.set(readable_error(ValueError(str(error))) if error else info)

    def _run_memory(self, run_id: str) -> Path:
        return self.project_root / "work" / "run-context" / f"{run_id}.json"

    def _remember_run(self, run_id: str, spec: JobSpec, output: str, context: dict) -> None:
        """Worker thread: what «Resume» needs to save the folder and run log."""
        try:
            from dataclasses import asdict
            from metapool.runtime.store import atomic_json
            path = self._run_memory(run_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            data = {"schema_version": 1, "output": output,
                    "context": {key: value for key, value in context.items() if key != "monotonic"},
                    "spec": json.loads(json.dumps(asdict(spec), default=str))}
            atomic_json(path, data)
        except (OSError, TypeError, ValueError):
            pass  # only a convenience: the job itself is pinned in its own manifest

    def _recalled_run(self, run_id: str) -> tuple[JobSpec, str, dict] | None:
        try:
            data = json.loads(self._run_memory(run_id).read_text(encoding="utf-8"))
            raw = data["spec"]
            spec = JobSpec(**dict(raw, profile=KaijuProfile(**raw["profile"]),
                                  extra_samples=tuple(tuple(pair) for pair in raw.get("extra_samples", ())),
                                  sample_labels=tuple(raw.get("sample_labels", ()))))
            return spec, data.get("output") or "", dict(data["context"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def resume(self) -> None:
        record = self._selected_record()
        if record is None or self.busy:
            return
        run_id = record["run_id"]
        self._run_id = run_id
        self._clear_result(t("Resuming the selected job; earlier results are available in the job history."))
        self.status.set(t("Checking pinned files and checkpoints…"))
        recalled = self._recalled_run(run_id)

        def action() -> Path:
            path = self.controller.execute(run_id, cancel_event=self._stop_requested)
            # saved where the user chose when the job was started, with its run log
            # (the log names the first start; its duration is that of the resumed run)
            if recalled is not None and recalled[1]:
                spec, output, context = recalled
                context = dict(context, monotonic=resumed_at, resumed=True)
                try:
                    self._send("saved", self._save_run_folder(path, run_id, spec, Path(output), context))
                except Exception as error:
                    self._send("save_failed", error)
            else:
                self._send("not_saved", run_id)
            return path
        resumed_at = time.monotonic()
        self._background(action, "completed", cancellable=True, scope="analysis")

    def show_selected_result(self) -> None:
        record = self._selected_record()
        if record is None or self.busy:
            return
        if self.using_wsl and record.get("state") == "completed":
            self._run_id = record["run_id"]
            # the results are copied from Linux the first time: gigabytes may be stopped, and are kept there
            self._background(lambda: self.controller.execute(record["run_id"], cancel_event=self._stop_requested), "completed",
                             cancellable=True)
            return
        if record.get("result_path"):
            self.show_result(Path(record["result_path"]), record)

    def show_result(self, path: Path, record: dict | None = None) -> None:
        try:
            self._show_result(path, record)
        except Exception:
            # Do not leave an old table paired with another job's export paths.
            self._clear_result(t("Could not open the result. Choose an available completed analysis in Jobs."))
            raise

    def _clear_result(self, message: str) -> None:
        self._report = {}
        self._view_result = self._result_base = None
        self.result_tree.delete(*self.result_tree.get_children())
        self.taxa_tree.delete(*self.taxa_tree.get_children())
        self._clear_groups()
        self.result_info.set(message)
        self.result_line.set(message)
        self.numbers.pack_forget()
        self.taxa_page_info.set(t("No result open."))
        self.taxa_footer.set("")
        self.taxa_lineage.set("")
        self._batch_entries = []
        self.sample_box.configure(values=(t(ALL_SAMPLES),), state="disabled")
        self.result_sample.set(t(ALL_SAMPLES))
        self.sample_info.set(t("Single-sample result."))
        for button in (self.export_button, self.folder_button, self.html_button, self.previous_page, self.next_page,
                       self.krona_button, self.save_folder_button):
            button.state(["disabled"])

    def _show_result(self, path: Path, record: dict | None = None) -> None:
        if self.using_wsl:
            view = self.controller.result_view(path)
            if record is None or record.get("run_id") != view["run_id"]:
                # Counts, mode and percentage denominators come from the run that
                # owns this table, never from another history row.
                record = self._history.get(view["run_id"])
            counts = {name: view["summary"][name] for name in ("objects", "classified", "unclassified") if name in (view.get("summary") or {})}
            record = dict(record or {}, **view, **counts)       # the counts of the certified result, not of the job's state
        # reads before MetaCleaner removed the host, from the run's remembered context
        from metapool.cleaner.provenance import before_cleaning
        recalled = self._recalled_run(record["run_id"]) if record and record.get("run_id") else None
        self._result_cleaning = recalled[2].get("cleaning") if recalled else None
        record = dict(record or {}, objects_before_cleaning=before_cleaning(self._result_cleaning, None),
                      cleaning_number=None)
        self._result_base = (dict(record or {}), path)
        self._report = record or {}
        self._batch_entries = self._load_batch_entries()
        if self._batch_entries:
            values = [t(ALL_SAMPLES)] + [f"{entry['number']:02d} — {entry['label']}" for entry in self._batch_entries]
            self.sample_box.configure(values=values, state="readonly")
            self.sample_info.set(t("Batch of {count} samples: choose a sample or view all together.",
                                   count=len(self._batch_entries)))
        else:
            self.sample_box.configure(values=(t(ALL_SAMPLES),), state="disabled")
            self.sample_info.set(t("Single-sample result."))
        self.result_sample.set(t(ALL_SAMPLES))
        self.taxa_rank.set(t(TAXA_LEVELS[0][1]))
        self._render_result(path, record)
        self.tabs.select(self.result_tab)

    def compare_with_kaiju_out(self) -> None:
        """Compare the shown result with another kaiju.out: per read and per rank table."""
        if self.busy:
            return
        record = (self._result_base or ({}, None))[0]
        run_id = record.get("run_id")
        if not self.using_wsl or not run_id:
            messagebox.showinfo("MetaPool", t("First open a finished result from the Linux runtime (Jobs tab)."),
                                parent=self.root)
            return
        sample = None
        if self._batch_entries:
            chosen = self.result_sample.get()
            if chosen == t(ALL_SAMPLES):
                messagebox.showinfo("MetaPool", t("In a batch, choose the sample to compare."), parent=self.root)
                return
            sample = int(chosen.split(" ", 1)[0])
        path = filedialog.askopenfilename(parent=self.root, title=t("Another Kaiju result (kaiju.out)"),
                                          filetypes=[(t("Kaiju output"), "*.out *.txt *.tsv *.gz"), (t("All files"), "*.*")])
        if not path:
            return
        self._comparison_target = {"run_id": run_id, "sample": sample, "other": path}
        self.status.set(t("Comparing with {name}: copying the file and building rank tables in Linux…", name=Path(path).name))
        self._background(lambda: self.controller.compare_kaiju_out(run_id, path, sample), "comparison")

    @staticmethod
    def comparison_text(report: dict, target: dict) -> str:
        reads = report["reads"]
        lines = [t("MetaPool result comparison"), "",
                 t("MetaPool result: job {run}", run=report.get("run_id", target.get("run_id"))) +
                 (t(", sample {number}", number=target["sample"]) if target.get("sample") else ""),
                 t("Other file: {path}", path=target.get("other", "")),
                 t("RESULT: {verdict}", verdict=t("identical") if report["equal"] else t("differences found")), "",
                 t("Reads: MetaPool {ours}, other file {other}", ours=i18n.number(reads["reads_metapool"]),
                   other=i18n.number(reads["reads_other"])),
                 t("Classified: MetaPool {ours}, other file {other}", ours=i18n.number(reads["classified_metapool"]),
                   other=i18n.number(reads["classified_other"])),
                 t("Only in MetaPool: {a}; only in the other file: {b}", a=i18n.number(reads["only_in_metapool"]),
                   b=i18n.number(reads["only_in_other"])),
                 t("Status differences: {a}; taxid differences: {b}", a=i18n.number(reads["status_differences"]),
                   b=i18n.number(reads["taxid_differences"])),
                 (t("Length/score differences: {count}", count=i18n.number(reads["length_differences"])) if reads["length_compared"]
                  else t("Length/score not compared: the other file has no 4th column.")), ""]
        for example in reads.get("examples", []):
            lines.append(f"  {example['kind']}: {example['read']}  MetaPool {example['metapool']}  ≠  {example['other']}")
        lines.append(t("Rank tables (kaiju2table, this database's taxonomy):"))
        other = t("other")
        for rank, table in report["ranks"].items():
            lines.append(f"  {rank}: " + (t("identical ({rows} rows)", rows=table["rows_metapool"]) if table["equal"]
                                          else t("rows differ: {count}", count=table["different_rows"])))
            for row in table.get("examples", [])[:10]:
                lines.append(f"      {row['taxon_id']} {row['taxon_name']}: MetaPool {row['metapool']}, "
                             f"{other} {row['other']}")
        return "\n".join(lines) + "\n"

    def _show_comparison(self, report: dict) -> None:
        target = getattr(self, "_comparison_target", {}) or {}
        text = self.comparison_text(report, target)
        verdict = t("The results are identical.") if report["equal"] else t("There are differences; see the report.")
        self.status.set(t("Comparison finished. ") + verdict)
        name = f"comparison_{report.get('run_id', 'result')}" + (f"_s{target['sample']:02d}" if target.get("sample") else "")
        if messagebox.askyesno("MetaPool", verdict + "\n\n" + text[:1500] + t("\n\nSave the comparison report?"),
                               parent=self.root):
            saved = filedialog.asksaveasfilename(parent=self.root, title=t("Comparison report"), initialfile=name + ".txt",
                                                 defaultextension=".txt", filetypes=[("Text", "*.txt")])
            if saved:
                not_of_results(Path(saved))
                Path(saved).write_text(text, encoding="utf-8", newline="\r\n")
                # after the whole name just agreed to: a file of the user's with that name but for its ending stays theirs
                Path(saved + ".json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _load_batch_entries(self) -> list[dict]:
        report = getattr(self, "_report", None) or {}
        root = self._results_root()
        if "batch_samples" in report:
            # The client says whether this job's results hold the index of its samples: in a folder of
            # the user's choosing, a file of that name from elsewhere is not this analysis's.
            index = Path(report["batch_samples"]) if report["batch_samples"] else None
        else:
            index = root / "batch" / "samples.json" if root is not None else None
        if index is None or not io_path(index).is_file():
            return []
        try:
            return list(json.loads(io_path(index).read_text(encoding="utf-8"))["samples"])
        except (OSError, ValueError, KeyError, TypeError):
            return []

    def _select_result_sample(self) -> None:
        if self._result_base is None:
            return
        try:
            with smooth.held(self.result_tab):
                self._show_result_sample()
        except Exception:       # half of the page would be of the sample before it
            self._clear_result(t("Could not open the result. Choose an available completed analysis in Jobs."))
            raise

    def _show_result_sample(self) -> None:
        record, path = self._result_base
        choice = self.result_sample.get()
        entry = next((item for item in self._batch_entries
                      if choice.startswith(f"{item['number']:02d} — ")), None)
        if entry is None:
            self._render_result(path, dict(record))
            return
        self._report = dict(record)
        results_root = Path(self._results_root())
        report = results_root / entry["folder"] / "report"
        sample = dict(record, results_root=str(results_root), report_path=str(report), objects_tsv=str(report / "objects.tsv"),
                      objects_csv=str(report / "objects.csv"), taxa_tsv=str(report / "taxa.tsv"),
                      html_report=str(report / "report.html"), objects=entry["objects"],
                      classified=entry["classified"], unclassified=entry["objects"] - entry["classified"])
        from metapool.cleaner.provenance import before_cleaning
        sample["objects_before_cleaning"] = before_cleaning(getattr(self, "_result_cleaning", None), entry["number"])
        sample["cleaning_number"], sample["sample_label"] = entry["number"], entry["label"]
        # This sample's own Krona chart, not the batch chart opened on sample 1.
        own_krona = results_root / entry["folder"] / "kaiju" / "krona.html"
        if io_path(own_krona).is_file():
            sample["krona_html"] = str(own_krona)
        self._render_result(report / "objects.tsv", sample, sample_label=entry["label"])

    def _render_result(self, path: Path, record: dict | None, *, sample_label: str | None = None) -> None:
        self._report = record or {}
        if record and record.get("objects_tsv"):
            path = Path(record["objects_tsv"])
        self.result_tree.delete(*self.result_tree.get_children())
        second = False
        for row in preview_rows(path):
            if row and row[0] in {"ordinal", "object_id", "read_id", "id", "status"}:
                # Kaiju raw data is status-first; exported tables are ID-first.
                continue
            name1 = name2 = taxon = ""
            if len(row) in {7, 10} and row[0].isdigit():
                # 10 columns: objects table with kaiju-addTaxonNames name/rank/path.
                _, object_id, name1, name2, status, taxid, metric = row[:7]
                taxon = row[7] if len(row) == 10 else ""
            else:
                if len(row) >= 3 and row[0] in {"C", "U"}:
                    row = [row[1], row[0], *row[2:]]
                object_id, status, taxid, metric = [*row, *[""] * 4][:4]
            if status == "U":
                taxid, taxon, metric = "—", t("Unclassified"), "—"
            self.result_tree.insert("", "end", values=(object_id, taxon or (t("Classified") if status == "C" else ""), taxid,
                                                       metric or "—", name1, name2))
            second = second or bool(name2)
        theme.stripe(self.result_tree)
        self.result_tree.hide(*() if second else ("name2",))         # single reads have no R2
        self._view_result = io_path(path).resolve()
        self.export_button.state(["disabled" if self._busy else "!disabled"])      # another sample chosen meanwhile
        self.folder_button.state(["!disabled"])
        execution = record.get("spec", {}).get("mode") if record else None
        if execution == "experimental_parts":
            prefix = t("Experimental result: known differences from single-database Kaiju. ")
        elif execution == "mem_replay":
            prefix = t("MEM over all parts: the same answers as single-database Kaiju in MetaPool's checks "
                       "(including nr_euk 2023 in 47 parts); not a proof for every database. ")
        elif execution == "greedy_replay":
            prefix = t("Greedy over all parts: the same answers as single-database Kaiju in MetaPool's checks on "
                       "small data and a medium database; not yet compared on a large database. ")
        else:
            prefix = t("Analysis result. ")
        if sample_label:
            prefix += t("Sample “{label}”. ", label=sample_label)
        elif getattr(self, "_batch_entries", None):
            prefix += t("All samples of the batch together. ")
        search_mode = record.get("spec", {}).get("profile", {}).get("mode") if record else None
        metric_title = {"mem": t("Match length (aa)"), "greedy": t("Best Greedy score")}.get(search_mode, t("Length / score"))
        self.result_tree.retitle("metric", metric_title)
        counts = (t("Objects: {objects}; classified: {classified}; unclassified: {unclassified}. ",
                    **{name: i18n.number(record[name]) for name in ("objects", "classified", "unclassified")})
                  if record and "objects" in record else "")
        self.result_info.set(prefix + counts + str(public_path(path)))
        run_id = (record or {}).get("run_id") or ""
        self.result_line.set(", ".join(word for word in (
            sample_label, history_started(run_id), history_mode(record or {}) or t("Analysis result. ").strip(" ."), run_id) if word)
            + (". " + prefix.strip() if execution == "experimental_parts" else ""))
        self.html_button.state(["!disabled"] if record and record.get("html_report") else ["disabled"])
        self.krona_button.state(["!disabled"] if record and record.get("krona_html") else ["disabled"])
        self.save_folder_button.state(["!disabled"] if self._results_root() else ["disabled"])
        self._taxa_offset = 0
        self._taxa_total = 0
        self._taxa_has_ranks = False
        if record and record.get("report_path"):
            from metapool.results.report import report_has_ranks
            self._taxa_has_ranks = report_has_ranks(record["report_path"])
        if not self._taxa_has_ranks:
            self.taxa_rank.set(t(TAXA_LEVELS[0][1]))
        self.taxa_rank_box.state(["!disabled", "readonly"] if self._taxa_has_ranks else ["disabled"])
        self._taxa_page(0)
        self._refresh_groups()
        self._show_numbers(record)

    def _build_groups(self) -> None:
        tab = self.groups_tab
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(0, weight=1)
        tab.rowconfigure(4, weight=2)
        frame, self.groups_tree = widgets.table(tab, (
            ("group", t("Group"), 370, "w", True), ("share_all", t("Share of all"), 80, "e", False),
            ("objects", t("Objects"), 80, "e", False), ("share_classified", t("Share of classified"), 90, "e", False),
            ("taxa", t("Number of taxa"), 70, "e", False)), height=7, selectmode="browse", edge=False, bars=True, spare={"share_classified": 90})
        frame.grid(row=0, column=0, sticky="nsew")
        self.groups_tree.bind("<<TreeviewSelect>>", lambda _: self._show_group_taxa())
        self.groups_info = tk.StringVar(value=t("Groups appear when the analysis has completed."))
        ttk.Frame(tab, style="Line.TFrame", height=1).grid(row=1, column=0, sticky="ew")
        line = ttk.Frame(tab, style="Head.TFrame", padding=px(14, 6))
        line.grid(row=2, column=0, sticky="ew")
        widgets.Help(line, t("Each classified object is counted in one group, from the lineage of "
                             "its final taxid (NCBI). Fungi are shown apart from other eukaryotes."), ground="Head.").pack(side="right")
        widgets.Words(line, textvariable=self.groups_info, style="Head.Strong.TLabel").pack(side="left", fill="x", expand=True)
        ttk.Frame(tab, style="Line.TFrame", height=1).grid(row=3, column=0, sticky="ew")
        frame, self.group_taxa_tree = self._taxa_table(tab, height=6)
        frame.grid(row=4, column=0, sticky="nsew")
        self._groups: list[dict] = []

    def _clear_groups(self) -> None:
        self._groups = []
        self.groups_tree.delete(*self.groups_tree.get_children())
        self.group_taxa_tree.delete(*self.group_taxa_tree.get_children())
        self.groups_info.set(t("Groups appear when the analysis has completed."))

    def _refresh_groups(self) -> None:
        from metapool.results.groups import group_summary, has_lineage
        from metapool.results.report import _open_report
        self._clear_groups()
        report = (getattr(self, "_report", None) or {}).get("report_path")
        if not report:
            return
        db = _open_report(report)
        try:
            if not has_lineage(db):
                self.groups_info.set(t("This report has no lineages (it was made by an earlier version or "
                                       "without nodes.dmp), so groups cannot be determined."))
                return
            self._groups = group_summary(db, self._report.get("unclassified"))
        finally:
            db.close()
        total = sum(row["objects"] for row in self._groups) or 1
        classified = total - next(row["objects"] for row in self._groups if row["group"] == "unclassified")
        top = max((row["objects"] for row in self._groups), default=0)
        for row in self._groups:
            unclassified = row["group"] == "unclassified"
            share = i18n.percent(100 * row["objects"] / classified, 2) if not unclassified and classified else "—"
            self.groups_tree.insert("", "end", iid=row["group"], text=t(GROUP_LABELS[row["group"]]),
                                    image=theme.bar(self.groups_tree, row["objects"], top), values=(
                i18n.percent(100 * row["objects"] / total, 2), i18n.number(row["objects"]), share,
                "—" if unclassified else i18n.number(row["taxa"])))
        theme.stripe(self.groups_tree)
        self.groups_info.set(t("Select a group to see its taxa."))

    def _show_group_taxa(self) -> None:
        from metapool.results.groups import group_taxa
        from metapool.results.report import _open_report
        self.group_taxa_tree.delete(*self.group_taxa_tree.get_children())
        selected = self.groups_tree.selection()
        report = (getattr(self, "_report", None) or {}).get("report_path")
        if not selected or not report or selected[0] == "unclassified":
            return
        db = _open_report(report)
        try:
            rows = group_taxa(db, selected[0])
        finally:
            db.close()
        self._add_taxa(self.group_taxa_tree, rows, sum(row["objects"] for row in self._groups) or 1,
                       max((row["objects"] for row in rows), default=0))
        # The group's own taxa count; the list itself stops at 1000 rows.
        count = next((row["taxa"] for row in self._groups if row["group"] == selected[0]), len(rows))
        self.groups_info.set(t("Group “{group}”: {count} taxa. Shares are of all input objects.",
                               group=t(GROUP_LABELS[selected[0]]), count=count)
                             + (t(" The first {shown} are shown.", shown=len(rows)) if len(rows) < count else ""))

    def _taxa_level(self) -> str:
        return {t(label): key for key, label in TAXA_LEVELS}.get(self.taxa_rank.get(), "final")

    def _taxa_reset(self) -> None:
        self._taxa_offset = 0
        self._taxa_page(0)

    def _taxa_sort_by(self, key: str) -> None:
        if self._taxa_sort == key:
            self._taxa_descending = not self._taxa_descending
        else:
            # Counts read best largest-first; names and ids alphabetically.
            self._taxa_sort, self._taxa_descending = key, key == "objects"
        self._taxa_reset()

    def _taxa_selected(self) -> None:
        """The whole lineage of the chosen row, under the table."""
        chosen = self.taxa_tree.selection()
        path = self.taxa_tree.set(chosen[0], "path") if chosen else ""
        self.taxa_lineage.set(f"{t('Lineage')}: {path}" if path else "")

    def _taxa_page(self, delta: int) -> None:
        from metapool.results.report import rank_footer, search_taxa
        self.taxa_tree.delete(*self.taxa_tree.get_children())
        self.taxa_footer.set("")
        self.taxa_lineage.set("")
        if not getattr(self, "_report", None) or not self._report.get("report_path"):
            self.taxa_page_info.set(t("No report was found for this result."))
            self.previous_page.state(["disabled"])
            self.next_page.state(["disabled"])
            return
        level, search = self._taxa_level(), self.taxa_search.get()
        self.taxa_expand_check.state(["!disabled"] if level != "final" else ["disabled"])
        if search != self._taxa_searched:       # typed since, and «Next» pressed instead of «Find»: from its first page
            self._taxa_searched, self._taxa_offset, delta = search, 0, 0
        self._taxa_offset = max(0, self._taxa_offset + delta)
        rows, self._taxa_total = search_taxa(self._report["report_path"], rank=level, search=search,
                                             sort=self._taxa_sort, descending=self._taxa_descending,
                                             offset=self._taxa_offset, limit=TAXA_PAGE,
                                             expand_viruses=self.taxa_expand_viruses.get())
        objects = self._report["objects"]
        before = self._report.get("objects_before_cleaning")
        self.taxa_before_check.state(["!disabled"] if before else ["disabled"])
        self._taxa_options.show(self.taxa_before_check, bool(before))     # only for samples from MetaCleaner
        if not before and self.taxa_before_cleaning.get():
            self.taxa_before_cleaning.set(False)
        if self.taxa_classified_only.get():
            denominator = objects - self._report.get("unclassified", 0)
        elif self.taxa_before_cleaning.get() and before:
            denominator = before  # all reads before MetaCleaner removed the host
        else:
            denominator = objects
        denominator = denominator or 1
        # whatever the page, the order or the search, the bars are against the largest taxon of the level:
        # a taxon has the same bar everywhere.
        largest, _ = search_taxa(self._report["report_path"], rank=level, limit=1,
                                 expand_viruses=self.taxa_expand_viruses.get())
        self._add_taxa(self.taxa_tree, rows, denominator, largest[0]["objects"] if largest else 0)
        arrow = "▼" if self._taxa_descending else "▲"
        for column, key in TAXA_SORT.items():
            title = self.taxa_tree.heading(column, "text").rstrip(" ▲▼")
            self.taxa_tree.retitle(column, f"{title} {arrow}" if key == self._taxa_sort and column != "percent" else title)
        self.previous_page.state(["!disabled"] if self._taxa_offset else ["disabled"])
        self.next_page.state(["!disabled"] if self._taxa_offset + TAXA_PAGE < self._taxa_total else ["disabled"])
        found = t(" (matching search)") if search.strip() else ""
        self.taxa_page_info.set(t("Taxa {first}–{last} of {total}{found}", first=self._taxa_offset + 1 if rows else 0,
                                  last=self._taxa_offset + len(rows), total=self._taxa_total, found=found))
        if level != "final":
            footer = rank_footer(self._report["report_path"], level)
            viruses = (t("Viruses are shown as separate rows") if self.taxa_expand_viruses.get()
                       else t("Viruses (all together): {count}", count=i18n.number(footer["viruses"])))
            self.taxa_footer.set(t("Counts at a level include all taxa below it, as in kaiju2table. {viruses}; "
                                   "assigned above this level: {above}; unclassified: {unclassified}.",
                                   viruses=viruses, above=i18n.number(footer["above"]), unclassified=i18n.number(footer["unclassified"])))
        elif not self._taxa_has_ranks:
            self.taxa_footer.set(t("This report has no lineages or rank summaries (it was made by an earlier "
                                   "version or without nodes.dmp); search and sorting still work."))

    def export(self) -> None:
        if self._view_result is None:
            return
        kind = self.export_kind.get()
        if kind == t(BATCH_EXPORT):
            root = self._results_root()
            source = root / "batch" / f"compare_{self._taxa_level()}.tsv" if root is not None else None
            if source is None or not io_path(source).is_file():
                messagebox.showinfo("MetaPool", t("Sample comparison exists only for a multi-sample batch made "
                                                  "by a newer version. The level is taken from the “Taxa” tab."), parent=self.root)
                return
            extension = ".tsv"
        elif kind in [t(item) for item in RANK_EXPORTS]:
            if not getattr(self, "_taxa_has_ranks", False):
                messagebox.showinfo("MetaPool", t("This report has no lineages or rank summaries. They appear in "
                                                  "results made by a newer version with nodes.dmp."), parent=self.root)
                return
            level = self._taxa_level()
            if kind == t(RANK_EXPORTS[1]) and level == "final":
                messagebox.showinfo("MetaPool", t("Choose a level (phylum, genus, species…) on the “Taxa” tab, "
                                                  "then export the summary again."), parent=self.root)
                return
            report = Path(self._report["report_path"])
            source = report / "taxa_detail.tsv" if kind == t(RANK_EXPORTS[0]) else report / "ranks" / f"{level}.tsv"
            extension = ".tsv"
        else:
            key = {t("Reads (TSV)"): "objects_tsv", t("Reads (CSV)"): "objects_csv", t("Taxa (TSV)"): "taxa_tsv"}[kind]
            source = Path(self._report[key]) if self._report.get(key) else self._view_result
            extension = ".csv" if key == "objects_csv" else ".tsv"
        destination = filedialog.asksaveasfilename(parent=self.root, title=t("Export full table"),
                                                 defaultextension=extension, initialfile="metapool-results" + extension,
                                                 filetypes=[(t("Table"), "*" + extension), (t("All files"), "*.*")])
        if destination:
            self.status.set(t("Exporting the full table…"))
            def action() -> Path:
                export_result(source, Path(destination))
                return Path(destination)
            self._background(action, "export")

    def _open_result_folder(self) -> None:
        if self._view_result:
            open_path(self._view_result.parent)

    def _results_root(self) -> Path | None:
        report = getattr(self, "_report", None) or {}
        if report.get("results_root"):
            return Path(report["results_root"])
        if report.get("report_path"):
            return Path(report["report_path"]).parent
        return None

    def _run_labels(self, record: dict) -> list[str]:
        """A job's samples by the names the user knows. The record of a batch has them; that of one sample
        names only Linux's own copy of the reads (input.gz), so its name is what the window kept of the start,
        and the job's own ID when it kept nothing (a job of the command line or of another PC)."""
        spec, run_id = record.get("spec") or {}, record.get("run_id") or ""
        if spec.get("sample_labels"):
            return [str(label) for label in spec["sample_labels"]]
        recalled = self._recalled_run(run_id) if run_id else None
        try:
            kept = [str(sample["label"]) for sample in recalled[2]["samples"]] if recalled else []
        except (KeyError, TypeError):
            kept = []
        if kept and all(kept):
            return kept
        files = [spec.get("input1")] + [first for first, _ in spec.get("extra_samples") or ()]
        names = [str(first or "").replace("\\", "/").rsplit("/", 1)[-1] for first in files]
        return [run_id if name in ("", "input.gz", "input.reads") else name for name in names]

    def _comparison_rows(self) -> list[tuple[str, int, str]]:
        """(run_id, sample number, label) of every sample of every finished analysis, newest first."""
        rows = []
        for run_id, record in sorted(self._history.items(), reverse=True):
            if record.get("state") != "completed":
                continue
            rows += [(run_id, number, label) for number, label in
                     enumerate(self._run_labels(dict(record, run_id=run_id)), 1)]
        return rows

    def _report_folder(self, run_id: str, number: int, cache: dict) -> Path:
        """The report folder of sample `number` of a finished analysis (its local copy)."""
        if run_id not in cache:
            view = {}
            if self.using_wsl:
                path = self.controller.execute(run_id)  # the same check and copy as «Show result»
                view = self.controller.result_view(path)
                results = Path(view["results_root"])
            else:
                results = Path(self._history[run_id]["result_path"]).parent
            # The index the certificate pins, where the client says which that is.
            index = view.get("batch_samples", str(results / "batch" / "samples.json"))
            cache[run_id] = io_path(results), io_path(index) if index else None
        results, index = cache[run_id]
        if index is not None and index.is_file():
            entry = next(item for item in json.loads(index.read_text(encoding="utf-8"))["samples"]
                         if item["number"] == number)
            return results / entry["folder"] / "report"
        return results / "report"

    def _compare_dialog(self) -> None:
        """Samples against controls at one rank (docs/metacleaner_reads_design.md, option D). Two
        samples or more without a control too; every «Compare» writes a folder with the comparative Krona, the
        report and the table into <MetaPool folder>/MetaPool-comparisons (results/compare_report.py)."""
        if self.busy:
            return
        form = getattr(self, "_comparison_form", None)
        if form is not None and form["dialog"].winfo_exists():      # one at a time: an answer goes to the dialog that asked
            smooth.front(form["dialog"])
            return
        rows = self._comparison_rows()
        if not rows:
            messagebox.showinfo(t("Sample comparison"), t("No finished analyses to compare."), parent=self.root)
            return
        dialog = smooth.dialog(self.root, t("Sample comparison"), size=px(1000, 700))
        frame = ttk.Frame(dialog, padding=px(18))
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=t("A click on a row sets its role: sample → control → not included. Mark two samples "
                                "or more; a control is optional (for example, fish as the samples and the water they "
                                "lived in as the control). The square is the sample's colour in the chart. Reads and "
                                "analyses are not changed: finished results are compared."),
                  wraplength=px(860)).pack(anchor="w")
        table, pick = widgets.framed(frame, columns=("role", "started", "label"), show="tree headings",
                                     height=min(10, max(4, len(rows))), selectmode="none")
        pick.column("#0", width=px(34), minwidth=px(34), stretch=False)
        for column, title, width in (("role", t("Role"), 120), ("started", t("Run started"), 150),
                                     ("label", t("Sample"), 420)):
            pick.heading(column, text=title)
            pick.column(column, width=px(width))
        widgets.align(pick)
        table.pack(fill="x", pady=px(8, 0))
        roles: dict[str, str] = {}
        for index, (run_id, number, label) in enumerate(rows):
            pick.insert("", "end", iid=str(index), values=("", history_started(run_id), f"{number:02d} — {label}"))
        names = {"sample": t("Sample"), "control": t("Control")}
        squares: dict[str, tk.PhotoImage] = {}

        def paint() -> None:
            """The square of each marked row: its colour in the chart (samples first, then controls)."""
            from metapool.results.compare_tree import series_colours
            marked = sorted((row for row in roles if roles[row]), key=int)
            ordered = [row for row in marked if roles[row] == "sample"] + [row for row in marked if roles[row] == "control"]
            colours = dict(zip(ordered, series_colours([roles[row] for row in ordered])[0]))
            for row in pick.get_children():
                colour = colours.get(row)
                if colour and colour not in squares:
                    squares[colour] = tk.PhotoImage(master=dialog, width=px(14), height=px(14))
                    squares[colour].put(colour, to=(1, 1, px(14) - 1, px(14) - 1))
                pick.item(row, image=squares[colour] if colour else "")

        def cycle(event) -> None:
            row = pick.identify_row(event.y)
            if row:
                roles[row] = {"": "sample", "sample": "control", "control": ""}[roles.get(row, "")]
                pick.set(row, "role", names.get(roles[row], ""))
                paint()
        pick.bind("<Button-1>", cycle)

        settings = ttk.Frame(frame)
        settings.pack(fill="x", pady=px(8, 0))
        ttk.Label(settings, text=t("Level")).pack(side="left")
        levels = {t(label): key for key, label in TAXA_LEVELS if key != "final"}
        level = tk.StringVar(value=t(dict(TAXA_LEVELS)["genus"]))
        ttk.Combobox(settings, textvariable=level, values=list(levels), state="readonly", width=20).pack(
            side="left", padx=px(6, 16))
        ttk.Label(settings, text=t("Fold difference")).pack(side="left")
        fold = tk.StringVar(value="2")
        ttk.Spinbox(settings, from_=1.5, to=100, increment=0.5, textvariable=fold, width=6).pack(side="left", padx=px(6, 16))
        ttk.Label(settings, text=t("Min. reads")).pack(side="left")
        min_reads = tk.StringVar(value="10")
        ttk.Spinbox(settings, from_=1, to=100000, textvariable=min_reads, width=8).pack(side="left", padx=px(6, 16))
        show = tk.StringVar(value=t("All taxa"))
        show_box = ttk.Combobox(settings, textvariable=show, values=(t("All taxa"), t("Differences only")),
                                state="readonly", width=20)
        show_box.pack(side="right")
        ttk.Label(settings, text=t("Show")).pack(side="right", padx=px(16, 6))

        table, result = widgets.framed(frame, across=True, columns=("category", "taxon"), height=5)
        # The buttons and the note stay at the bottom; the table takes the height that is left.
        buttons = ttk.Frame(frame)
        buttons.pack(side="bottom", fill="x", pady=px(8, 0))
        note = tk.StringVar(value="")
        ttk.Label(frame, textvariable=note, style="Muted.TLabel", wraplength=px(860)).pack(side="bottom", anchor="w",
                                                                                       pady=px(6, 0))
        table.pack(fill="both", expand=True, pady=px(8, 0))
        form = {"dialog": dialog, "pick": pick, "roles": roles, "rows": rows, "result": result, "note": note,
                "level": level, "levels": levels, "fold": fold, "min_reads": min_reads, "cycle": cycle, "data": None,
                "folder": None, "show": show, "sort": None, "pending": False, "paint": paint, "squares": squares}

        def run() -> None:
            if self.busy:       # the dialog stays open while an analysis runs, and «Comparing…» stood there for ever
                note.set(t("Wait until the current action ends."))
                return
            from metapool.results.compare import compare, read_profile
            from metapool.results.compare_report import comparisons_folder, write_comparison
            marked = sorted(((int(row), value) for row, value in roles.items() if value))
            chosen = {role: [rows[index] for index, value in marked if value == role] for role in ("sample", "control")}
            if not chosen["sample"] or len(chosen["sample"]) + len(chosen["control"]) < 2:
                messagebox.showinfo(t("Sample comparison"), t("Mark at least two samples, or a sample and a control."),
                                    parent=dialog)
                return
            try:
                settings_ = dict(fold=float(fold.get().replace(",", ".")), min_reads=int(min_reads.get()))
            except ValueError:
                messagebox.showerror(t("Sample comparison"), t("Check the comparison numbers."), parent=dialog)
                return
            rank, rank_label, language = levels[level.get()], level.get(), i18n.language()
            picked, split = chosen["sample"] + chosen["control"], len(chosen["sample"])
            target = comparisons_folder(self.project_root)

            def action():
                cache: dict = {}
                reports = [self._report_folder(run_id, number, cache) for run_id, number, _ in picked]
                profiles = [read_profile(report, rank, f"{history_started(run_id)} {number:02d} {label}")
                            for report, (run_id, number, label) in zip(reports, picked)]
                data = compare(profiles[:split], profiles[split:], **settings_)
                sources = [{"run_id": run_id, "sample": number, "started": history_started(run_id)}
                           for run_id, number, _ in picked]
                folder = write_comparison(target, result=data, reports=reports, sources=sources, rank=rank,
                                          rank_label=rank_label, translate=t, language=language,
                                          version=display_version())
                return {"result": data, "folder": folder}
            note.set(t("Comparing…"))
            form["pending"] = True
            self._background(action, "control_comparison")
        ttk.Button(buttons, text=t("Compare"), style="Accent.TButton", command=run).pack(side="right")

        def save() -> None:
            from metapool.results.compare import write_table
            if form["data"] is None:
                return
            target = filedialog.asksaveasfilename(parent=dialog, title=t("Save comparison table"),
                                                  defaultextension=".tsv", filetypes=[("TSV", "*.tsv"), ("CSV", "*.csv")])
            if target:
                not_of_results(Path(target))
                write_table(form["data"], target)
                note.set(t("Table saved: {path}", path=target))
        form["save"] = save
        ttk.Button(buttons, text=t("Save table…"), command=save).pack(side="right", padx=px(0, 8))

        def open_file(name: str) -> None:
            if form["folder"] is not None and io_path(Path(form["folder"]) / name).exists():
                open_path(Path(form["folder"]) / name)
        form["krona_button"] = ttk.Button(buttons, text="Krona", command=lambda: open_file("krona.html"), state="disabled")
        form["report_button"] = ttk.Button(buttons, text=t("Report"), command=lambda: open_file("report.html"),
                                           state="disabled")
        form["folder_button"] = ttk.Button(buttons, text=t("Open folder"), command=lambda: open_file(""), state="disabled")
        for button in (form["krona_button"], form["report_button"], form["folder_button"]):
            button.pack(side="left", padx=px(0, 8))
        form["open"] = open_file
        form["run"] = run
        form["fill"] = lambda: self._fill_comparison_table(form)
        show_box.bind("<<ComboboxSelected>>", lambda _event: form["fill"]())
        self._comparison_form = form

    def _fill_comparison_table(self, form: dict) -> None:
        """The comparison in the dialog's table: categories with a control, each sample's share without one;
        «Differences only» hides «similar» and «too few reads»; a click on a heading sorts by that column."""
        from metapool.results.compare import CATEGORIES
        data = form["data"]
        if data is None:
            return
        tree, labels, sort = form["result"], data["labels"], form["sort"]
        if data["controlled"]:
            columns = [("category", t("Summary"), 150, lambda row: CATEGORIES.index(row["category"])),
                       ("taxon", t("Taxon"), 190, lambda row: row["name"].lower()),
                       ("sample", t("Share in samples"), 110, lambda row: row["sample_share"]),
                       ("control", t("Share in control"), 110, lambda row: row["control_share"]),
                       ("difference", t("Difference, pp"), 90, lambda row: row["difference"]),
                       ("ratio", t("Ratio"), 80, lambda row: row["ratio"])]
            if data["tested"]:
                columns.append(("q", "q", 80, lambda row: 2.0 if row["q"] is None else row["q"]))
        else:
            columns = [("taxon", t("Taxon"), 220, lambda row: row["name"].lower())]
            columns += [(f"s{index}", label if len(label) <= 26 else label[:25] + "…", 110,
                         lambda row, index=index: row["shares"][index]) for index, label in enumerate(labels)]
            columns += [("spread", t("Spread, pp"), 100, lambda row: row["spread"])]
        keys = {name: key for name, _, _, key in columns}
        tree.configure(columns=[name for name, _, _, _ in columns])
        for name, title, width, _ in columns:
            arrow = (" ▼" if sort[1] else " ▲") if sort and sort[0] == name else ""
            tree.heading(name, text=title + arrow, command=lambda name=name: self._sort_comparison(form, name))
            said = {row["category"] for row in data["rows"]} if name == "category" else ()
            width = max(px(width), widgets.room_for(tree, title + (arrow or " ▼"), [t(COMPARE_CATEGORIES[key]) for key in said]))
            tree.column(name, width=width, minwidth=width, anchor="w" if name in {"category", "taxon"} else "e", stretch=name == "taxon")
        widgets.align(tree)
        rows = data["rows"]
        if data["controlled"] and form["show"].get() == t("Differences only"):
            rows = [row for row in rows if row["category"] in COMPARE_DIFFERENCES]
        if sort and sort[0] in keys:
            rows = sorted(rows, key=keys[sort[0]], reverse=sort[1])
        tree.delete(*tree.get_children())
        # The tints of the report's labels: warm when more in the samples, cool when more in the
        # control, paler when not significant.
        for tag, colour in (("only_sample", "more"), ("enriched", "more"), ("enriched_ns", "more_pale"),
                            ("depleted_ns", "less_pale"), ("depleted", "less"), ("only_control", "less")):
            theme.tag(tree, tag, background=colour)
        for row in rows:
            if data["controlled"]:
                ratio = "∞" if math.isinf(row["ratio"]) else i18n.number(row["ratio"], 2)
                values = (t(COMPARE_CATEGORIES[row["category"]]), row["name"], i18n.percent(row["sample_share"], 3),
                          i18n.percent(row["control_share"], 3), i18n.written(f"{row['difference']:+.3f}").replace("-", "\u2212"), ratio,
                          "" if row["q"] is None else i18n.written(f"{row['q']:.3g}"))
            else:
                values = (row["name"], *(i18n.percent(share, 3) for share in row["shares"]), i18n.number(row["spread"], 3))
            tree.insert("", "end", values=values, tags=(row["category"],) if row["category"] else ())

    def _sort_comparison(self, form: dict, column: str) -> None:
        sort = form["sort"]
        form["sort"] = (column, not sort[1]) if sort and sort[0] == column else (column, column != "taxon")
        self._fill_comparison_table(form)

    def _show_control_comparison(self, payload: dict) -> None:
        from metapool.results.compare_report import counts_line
        form = getattr(self, "_comparison_form", None)
        if form is None or not form["dialog"].winfo_exists():
            return
        data, folder = payload["result"], payload["folder"]
        form.update(data=data, folder=folder, sort=None, pending=False)
        self._fill_comparison_table(form)
        if not data["controlled"]:
            text = t("No control marked: each sample's share only, without categories.")
        else:
            text = counts_line(data, t) + " " + (
                t("Significance: Welch's t-test on log shares, Benjamini–Hochberg correction (better with three "
                  "samples and three controls or more).") if data["tested"] else
                t("One sample or one control: ratio of shares only, no significance test."))
        form["note"].set(text + " " + t("Comparison saved: {path}", path=str(public_path(Path(folder)))))
        made = io_path(Path(folder) / "krona.html").is_file()
        form["krona_button"].state(["!disabled"] if made else ["disabled"])
        form["report_button"].state(["!disabled"])
        form["folder_button"].state(["!disabled"])
        self.status.set(t("Comparison saved: {path}", path=str(public_path(Path(folder)))))

    def _open_krona(self) -> None:
        if not self._report.get("krona_html"):
            return
        chart = Path(self._report["krona_html"])
        # samples cleaned by MetaCleaner opened a copy with the removed count in a corner.
        # Every chart does, with what it shows — a chart kept apart from its result says nothing by itself.
        from metapool.results.krona_note import NOTE_LIMIT_BYTES, keep_newest, krona_with_note
        note, copies = self._krona_note(), io_path(self.project_root) / "work" / "krona"
        try:
            small = io_path(chart).stat().st_size <= NOTE_LIMIT_BYTES
        except OSError:
            small = False
        if note and small:
            name = f"{self._report.get('run_id') or 'run'}_{self._report.get('cleaning_number') or 'all'}.html"
            try:
                chart = krona_with_note(io_path(chart), copies / name, note)
                keep_newest(copies)
            except (OSError, ValueError) as error:
                self.status.set(t("The chart with MetaPool's note did not open ({error}); the plain chart is open.",
                                  error=error))
        open_path(public_path(Path(chart)))

    def _krona_note(self) -> str:
        """What the chart shows: the sample, the job, the database, the counts, and MetaCleaner's count if there is
        one. The chart of a batch holds every sample and shows one at a time: its note says so, since the counts
        beside it are of all of them together."""
        from metapool.results.krona_note import cleaning_totals
        report = self._report or {}
        batch = Path(str(report.get("krona_html") or "")).parent.name == "batch"
        if batch and self._result_base is not None:
            report = self._result_base[0]      # also under one sample, when that sample has no chart of its own
        spec, run_id = report.get("spec") or {}, report.get("run_id") or ""
        sample = "" if batch else report.get("sample_label") or self._run_labels(report)[0]
        database = str(spec.get("database_root") or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        lines = [", ".join(word for word in ("" if sample == run_id else sample, history_started(run_id),
                                              history_mode(report), run_id, database) if word)]
        if spec.get("mode") == "experimental_parts":
            lines.append(t("Experimental result: known differences from single-database Kaiju. ").strip())
        if "objects" in report:
            lines.append((t("All samples of the batch together. ") if batch else "")
                         + t("Objects: {objects}; classified: {classified}; unclassified: {unclassified}. ",
                             **{name: i18n.number(report[name]) if name in report else ""
                                for name in ("objects", "classified", "unclassified")}).strip())
        totals = cleaning_totals(getattr(self, "_result_cleaning", None), report.get("cleaning_number"))
        if totals is not None:
            share = totals["removed"] / totals["before"] if totals["before"] else 0.0
            said = {"removed": i18n.number(totals["removed"]), "before": i18n.number(totals["before"]), "share": i18n.percent(100 * share, 2),
                    "unit": t("pairs") if totals["paired"] else t("reads"), "kept": i18n.number(totals["kept"])}
            lines.append(t("Removed as host: {removed} of {before} {unit} ({share}), left out by the trimming: {left}. The chart shows the "
                           "remaining {kept}.", left=i18n.number(totals["trimmed"]), **said) if totals["trimmed"] else
                         t("Removed as host: {removed} of {before} {unit} ({share}). The chart shows the remaining {kept}.", **said))
        if batch:
            lines.append(t("The chart shows one sample at a time: choose it in the list at the top left."))
        return "\n".join(line for line in lines if line)

    def save_results_folder(self) -> None:
        root = self._results_root()
        if root is None:
            return
        run_id = self._report.get("run_id") or root.parent.name     # of the result shown now, whichever is shown when a folder is chosen
        parent = filedialog.askdirectory(parent=self.root, title=t("Where to save the results folder"), mustexist=True)
        if not parent:
            return
        if self.busy:
            messagebox.showinfo("MetaPool", t("Wait until the current action ends."), parent=self.root)
            return
        self.status.set(t("Saving the results folder…"))

        def action() -> Path:
            from metapool.results.folder import save_results_folder
            return save_results_folder(root, Path(parent), run_id, claims=claims_of(self.project_root))
        self._background(action, "results_folder")

    def _open_html(self) -> None:
        if self._report.get("html_report"):
            open_path(Path(self._report["html_report"]))

    def open_debug(self) -> None:
        """«Debug…»: what analyses leave on the Linux disk, deleting what is no longer needed, and
        compacting the disk (gui/debug_window.py)."""
        if not self.using_wsl:
            messagebox.showinfo("MetaPool", t("“Debug…” looks at MetaPool's Linux disk: connect to Linux first."),
                                parent=self.root)
            return
        window = getattr(self, "_debug", None)
        if window is not None and window.exists():
            window.dialog.lift()
            return
        if self.busy or self._asked_by is not None:
            # also until the answers of a closed window's request have arrived (they are its own)
            messagebox.showinfo("MetaPool", t("Wait until the current action ends, then open “Debug…”."),
                                parent=self.root)
            return
        from metapool.gui.debug_window import DebugWindow
        self._debug = DebugWindow(self)

    def open_trim(self) -> None:
        """«Trim…»: the adapters and poor ends cut off the reads of the listed samples (gui/trim_window.py)."""
        needed = (t("Add samples first.") if not self._all_samples() else
                  t("The reads are trimmed in Linux (WSL): connect to Linux first.") if not self.using_wsl else
                  t("Wait until the current action ends.") if self.busy or self._asked_by is not None else "")
        if needed:
            messagebox.showinfo("MetaPool", needed, parent=self.root)
            return
        from metapool.gui.trim_window import TrimWindow
        self._trim = TrimWindow(self)

    def _open_selected_run(self) -> None:
        record = self._selected_record()
        if record:
            if self.using_wsl:
                if record.get("saved_folder"):     # the folder the turn is kept in
                    open_path(Path(record["saved_folder"]))
                elif record.get("result_path"):
                    open_path(Path(record["result_path"]).parent)
                else:
                    self.status.set(t("Job logs are kept in Linux. Open a completed result for a verified export."))
            else:
                open_path(self.project_root / "runs" / record["run_id"])

    def _choose_installed_database(self) -> None:
        dialog = smooth.dialog(self.root, t("Prepared database catalogue"), grab=True)
        frame = ttk.Frame(dialog, padding=px(18))
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=t("The list comes from package descriptions. Indexes and checksums are verified before an analysis."),
                  wraplength=px(730)).pack(anchor="w", pady=px(0, 8))
        ttk.Label(frame, text=t("Analysis method: {method}. Databases for the other method are grey; the method "
                                "is changed on the “Database & runtime” tab.", method=self.method.get()), style="Muted.TLabel",
                  wraplength=px(730)).pack(anchor="w", pady=px(0, 12))
        table, tree = widgets.table(frame, (("id", t("Database"), 330, "w", True), ("parts", t("Parts"), 70, "e", False),
                                            ("records", t("Protein records"), 130, "e", False),
                                            ("method", t("Method"), 190, "w", False)), height=12)
        theme.tag(tree, "unsuitable", foreground="off_text")
        table.pack(fill="both", expand=True)
        unsuitable: dict[str, str] = {}
        packages: dict[str, Path | str] = {}
        manifests = [] if self.using_wsl else sorted((self.project_root / "databases").glob("*/database.json"))
        if self.using_wsl:
            for path, description in self._wsl_catalog.get("databases", {}).items():
                packages[path] = path
                mismatch = self._method_mismatch(description)
                if mismatch:
                    unsuitable[path] = mismatch
                tree.insert("", "end", iid=path, tags=("unsuitable",) if mismatch else (),
                            values=(description["db_id"], len(description["parts"]), records(description),
                                    ", ".join(method_label(key) for key in self._database_methods(description))))
        for manifest in manifests:
            if manifest.parent.name.startswith("."):
                continue
            try:
                description = json.loads(manifest.read_text(encoding="utf-8"))
                if description.get("ready") is not True:
                    continue
                key = manifest.parent.name
                packages[key] = manifest.parent
                tree.insert("", "end", iid=key, values=(description["db_id"], len(description["parts"]), records(description)))
            except (OSError, ValueError, TypeError, KeyError):
                continue
        def choose(_=None) -> None:
            selected = tree.selection()
            if selected and selected[0] in unsuitable:
                messagebox.showwarning(t("Prepared database catalogue"), unsuitable[selected[0]], parent=dialog)
                return
            if selected:
                self.database.set(str(packages[selected[0]]))
                dialog.destroy()
        tree.bind("<Double-1>", choose)
        ttk.Button(frame, text=t("Choose database"), command=choose, style="Accent.TButton").pack(anchor="e", pady=px(12, 0))

    def _demo_dialog(self) -> None:
        dialog = smooth.dialog(self.root, t("Synthetic tiny example"), grab=True)
        frame = ttk.Frame(dialog, padding=px(18))
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=t("A small artificial database and reads to check the program. Installation uses "
                                "bundled files and needs no network."), wraplength=px(550)).pack(anchor="w")
        selected = tk.StringVar(value="monolithic")
        for title, kind in ((t("Single (monolithic) database"), "monolithic"), (t("Same proteins: 2 parts"), "two"), (t("Same proteins: 3 parts"), "three")):
            ttk.Radiobutton(frame, text=title, variable=selected, value=kind).pack(anchor="w", pady=px(4))
        ttk.Label(frame, text=t("The 2- and 3-part databases check the search over parts (MEM and Greedy): the "
                                "answer must match the monolithic database."), wraplength=px(550)).pack(anchor="w", pady=px(8))
        def install() -> None:
            kind = selected.get()
            dialog.destroy()
            self._install_demo(kind)
        ttk.Button(frame, text=t("Install example"), command=install, style="Accent.TButton").pack(anchor="e")

    def _linux(self):
        """The connected Linux worker; every database and engine action runs there."""
        if not self.using_wsl:
            raise ValueError(t("The Linux worker is not connected yet. Connect Linux (WSL)."))
        return self.controller

    def _install_demo(self, kind: str = "monolithic") -> None:
        self.status.set(t("Installing the local tiny example…"))
        self._background(lambda: self._linux().install_demo(kind), "database", scope="database")

    def _build_database_dialog(self) -> None:
        if self.busy:
            return
        if not self.using_wsl:
            messagebox.showerror(t("Database build"), t("The Linux worker is not connected yet. Connect Linux (WSL)."),
                                 parent=self.root)
            return
        if not self.controller.supports_database_build:
            messagebox.showerror(t("Database build"), t("This Linux worker version cannot build databases yet. Choose a newer runtime with “Linux version…”."), parent=self.root)
            return
        dialog = smooth.dialog(self.root, t("Build a protein database in Linux"), grab=True)
        frame = ttk.Frame(dialog, padding=px(18))
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)
        variables = {key: tk.StringVar() for key in ("prepared_fasta", "nodes", "names", "db_id", "part_count")}
        variables["part_count"].set("1")
        from datetime import datetime
        variables["db_id"].set("mydb-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
        # one build (the disk-saving one); it needs Kaiju's prepared form.
        ttk.Label(frame, text=t("Choose proteins in Kaiju's prepared form and their taxonomy. Each record is two "
                                "lines: >accession_taxid without a description (a taxid in the selected "
                                "nodes.dmp) and the whole sequence on one line in upper case, only the 20 amino "
                                "acids. kaiju-convertNR and kaiju-makedb write this form; another file is not "
                                "accepted, and MetaPool names the first record that does not fit."),
                  wraplength=px(730)).grid(row=0, column=0, columnspan=3, sticky="w", pady=px(0, 10))
        def field(row, label, key, directory=False):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=px(0, 10), pady=px(5))
            ttk.Entry(frame, textvariable=variables[key], width=65).grid(row=row, column=1, sticky="ew", pady=px(5))
            def pick():
                selected = (filedialog.askdirectory if directory else filedialog.askopenfilename)(parent=dialog)
                if selected:
                    variables[key].set(selected)
            ttk.Button(frame, text=t("Browse…"), command=pick).grid(row=row, column=2, padx=px(8, 0))
        field(1, t("Proteins FASTA"), "prepared_fasta")
        field(2, t("Taxonomy nodes.dmp"), "nodes")
        field(3, t("names.dmp (optional)"), "names")
        ttk.Label(frame, text=t("MetaPool keeps the new database version; the source files are copied and verified.") if native.HERE
                  else t("The new database version is stored in Linux; the Windows source files are copied and verified."),
                  wraplength=px(730)).grid(row=4, column=0, columnspan=3, sticky="w", pady=px(4))
        ttk.Label(frame, text=t("Database ID (Latin letters, digits, . _ -)")).grid(row=5, column=0, sticky="w", padx=px(0, 10), pady=px(5))
        ttk.Entry(frame, textvariable=variables["db_id"]).grid(row=5, column=1, sticky="ew", pady=px(5))
        # parts as large as the memory allows — every read is searched in
        # every part, so fewer parts means proportionally less work.
        memory = tk.StringVar(value=str(round((self._linux_memory() or 64 * 1024) / 1024)))
        ttk.Label(frame, text=t("Memory of the analysis PC (GiB)")).grid(row=6, column=0, sticky="w", padx=px(0, 10), pady=px(5))
        ttk.Spinbox(frame, from_=2, to=4096, textvariable=memory, width=10).grid(row=6, column=1, sticky="w", pady=px(5))
        ttk.Label(frame, text=t("Number of parts")).grid(row=7, column=0, sticky="w", padx=px(0, 10), pady=px(5))
        ttk.Spinbox(frame, from_=1, to=256, textvariable=variables["part_count"], width=10).grid(row=7, column=1, sticky="w", pady=px(5))
        plan_text = tk.StringVar()
        ttk.Label(frame, textvariable=plan_text, wraplength=px(730)).grid(row=8, column=0, columnspan=3, sticky="w", pady=px(4, 0))

        def recommend(*_):
            from metapool.database.sizing import GIB, index_bytes_from_fasta, plan_parts
            try:
                chosen = variables["prepared_fasta"].get().strip()
                fasta = selected_path(chosen).stat().st_size if chosen else 0  # also Explorer's quoted path
                if not fasta:
                    raise ValueError("no FASTA yet")
                ram = float(memory.get().replace(",", ".")) * GIB
                if not math.isfinite(ram):
                    raise ValueError("not a number of GiB")
                build = (self._linux_memory() or 0) * 1024 ** 2 or None
                plan = plan_parts(index_bytes_from_fasta(fasta), ram, build)
            except (OSError, ValueError):
                plan_text.set(t("Choose the FASTA: MetaPool suggests the number of parts for the PC's memory."))
                return
            variables["part_count"].set(str(plan["parts"]))
            plan_text.set(t("Recommended parts: {parts} of ~{part} GB index — search ~{search} GB, build "
                            "~{build} GB of memory. Fewer parts is faster: every read is searched in every part.",
                            parts=plan["parts"], part=i18n.number(plan['part_index_gb']), search=i18n.number(plan['search_ram_gb']),
                            build=i18n.number(plan['build_ram_gb'])))
        for variable in (variables["prepared_fasta"], memory):
            variable.trace_add("write", recommend)
        recommend()
        ttk.Label(frame, text=t("One part is a whole-index run. Several parts are searched part by part (MEM v2 "
                                "or Greedy): every read goes through every part and the answer is checked "
                                "against plain Kaiju. Building an index may need more RAM than searching."),
                  style="Warning.TLabel", wraplength=px(730)).grid(row=9, column=0, columnspan=3, sticky="w", pady=px(8))
        build_id = self.engine.get()
        def begin():
            try:
                import re
                parts = variables["part_count"].get().strip()
                count = int(parts) if re.fullmatch(r"[0-9]{1,3}", parts) else 0
                identifier = variables["db_id"].get().strip()
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", identifier):
                    raise ValueError(t("Enter the database ID with Latin letters, digits, dot, hyphen or underscore."))
                if not all(variables[key].get().strip() for key in ("prepared_fasta", "nodes")) or not 1 <= count <= 256:
                    raise ValueError(t("Choose a FASTA, nodes.dmp and a number of parts from 1 to 256."))
                threads = self._whole(t("CPU threads"), self.threads, 1)
                arguments = dict(prepared_fasta=selected_path(variables["prepared_fasta"].get()),
                                 nodes=selected_path(variables["nodes"].get()), db_id=identifier,
                                 part_count=count, threads=threads,
                                 names=selected_path(variables["names"].get()) if variables["names"].get().strip() else None,
                                 memory_budget_mb=int(self._memory_limit() * 1024))
            except ValueError as error:
                messagebox.showerror(t("Check the settings"), str(error), parent=dialog)
                return
            dialog.destroy()
            self._begin_database_build(arguments, build_id)
        button = ttk.Button(frame, text=t("Build database"), command=begin, style="Accent.TButton")
        button.grid(row=10, column=0, columnspan=3, sticky="e")
        # Kept for the actual-widget integration checks, not a second build API.
        self._database_build_form = {"dialog": dialog, "variables": variables, "button": button}

    def _begin_database_build(self, arguments: dict, build_id: str | None = None) -> None:
        self._run_id = None
        self._clear_result(t("Building a new database. Earlier results are available in the job history."))
        self.status.set(t("Checking proteins and taxonomy; building all indexes…"))
        self.progress.configure(value=0, maximum=max(arguments["part_count"], 1))
        def action():
            return self._linux().build_database(**arguments, cancel_event=self._stop_requested)
        self._background(action, "database", cancellable=True, scope="database")

    def _poll(self) -> None:
        # A failed preview must not lose the idle event or stop polling. Keep
        # draining subsequent events, and bound each Tk turn for responsiveness.
        for _ in range(64):
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                break
            try:
                self._handle_event(kind, payload)
            except Exception as error:
                import logging
                logging.getLogger("metapool.gui").exception("Cannot display worker event %s", kind)
                self.status.set(t("Could not show the details: ") + readable_error(error))
                if not self._closing:
                    messagebox.showerror(t("MetaPool: display"), readable_error(error), parent=self.root)
            finally:
                self.events.task_done()
            if self._closed:
                return
        if start.asked_to_show(self.project_root):
            self._show_window()
        if not self._closed:
            if self._busy_since is not None:
                self._tick()
            self._poll_id = self.root.after(100, self._poll)

    def _handle_event(self, kind: str, payload: object) -> None:
        if kind == "progress":
            event: ProgressEvent = payload
            note = getattr(self, "_turn_note", None)
            self.status.set((note + ": " if note else "") + i18n.runtime(event.message))
            self.progress.configure(maximum=max(event.total_parts, 1), value=event.completed_parts)
            self.progress_text.set(t("Parts: {done} / {total}", done=event.completed_parts, total=event.total_parts))
        elif kind == "run_id":
            self._run_id = str(payload)
        elif kind == "completed":
            self.refresh_history()
            record = self._history.get(self._run_id)
            if payload is not None:
                self.show_result(Path(payload), record)
            if getattr(self, "_saved_after_run", None) is False:
                # a job started elsewhere (command line, an earlier version) has no
                # chosen folder: say so instead of claiming it was saved
                self.status.set(t("The job is finished and its result is open. Save the results folder with "
                                  "“Save results folder…” on the Results tab."))
            elif getattr(self, "_saved_after_run", None) is None:
                self.status.set(t("All job stages completed; the result is saved."))
            self._saved_after_run = None
        elif kind == "turns_planned":
            self._pending_turns = payload      # asked once the planning thread has ended (idle)
        elif kind == "turn_note":
            self._turn_note = str(payload)
            self.status.set(self._turn_note)
        elif kind == "turn_released":
            self.refresh_history()
            from metapool.gui.turn_runner import room
            if payload.get("folder"):      # kept only in the chosen folder
                self.status.set(t("Turn {number} is finished and kept in {folder}; {freed} GiB were freed for the "
                                  "next turn.", number=payload["number"], folder=payload["folder"],
                                  freed=room(payload.get("freed_bytes") or 0)))
            else:
                self.status.set(t("Turn {number} is finished; {freed} GiB of the Linux disk were freed for the next "
                                  "turn.", number=payload["number"], freed=room(payload.get("freed_bytes") or 0)))
        elif kind == "turns_done":
            self._turn_note = None
            self.refresh_history()
            if payload.get("last"):
                self.show_result(Path(payload["last"]), self._history.get(self._run_id))
            self.status.set(t("The analysis in turns is finished: {samples} samples in {turns} turns. Each turn is a "
                              "job in Jobs; “Compare samples…” compares samples of different turns.",
                              samples=payload["samples"], turns=payload["turns"]))
            self._saved_after_run = None
        elif kind == "comparison":
            self._show_comparison(payload)
        elif kind == "wsl_connected":
            self._wsl_controller, self._wsl_catalog = payload
            self.controller = self._wsl_controller
            self._reset_backend_view()
            self.wsl_info.set(t("Linux worker connected; jobs and indexes are stored in Linux."))
            self.status.set(self._first_step())
            damaged = self._wsl_catalog.get("damaged") or []
            if damaged:
                # Never selectable; named here so that a missing database is explained.
                self.status.set(t("Linux is ready. Damaged databases are hidden from the list: {names}. Reason: {reason}",
                                  names=", ".join(entry["db_id"] for entry in damaged), reason=damaged[0]["error"]))
            self._show_state()
        elif kind == "history":
            self.refresh_history()
        elif kind in {"debug_survey", "debug_cleanup", "debug_compact", "trim_event", "trimmed"}:
            # to the window that asked (never to one opened since); closed meanwhile: nothing shown
            if self._asked_by is not None:
                self._asked_by.handle(kind, payload)
        elif kind == "worker_closed":
            self._shutdown_started = False
            if self._closing:
                self._destroy()
            else:
                self._connect_again = True      # once this thread has ended (idle)
        elif kind in {"preflight", "engine_inspection"}:
            details = payload
            inspection = details["engine_inspection"] if kind == "preflight" else details
            self._verified_engines[inspection["build_id"]] = inspection
            self._failed_engine_checks.pop(inspection["build_id"], None)
            self._describe_engine()
            if kind == "preflight":
                available = details.get("available_memory_mb")
                available_text = (t("Available RAM: {gib} GiB. ", gib=i18n.number(available / 1024, 1))
                                  if available is not None else "")
                self.status.set(t("Ready. ") + available_text + " ".join(i18n.runtime(warning) for warning in details.get("warnings", [])))
            else:
                self.status.set(t("Checksums, actual start-up and command line of the selected build are verified. Equivalence is assessed separately."))
        elif kind == "database":
            if self.using_wsl:
                self._wsl_catalog = self.controller.catalog_cache
            self.database.set(str(payload))
            self._describe_database()
            demo_candidates = (self.project_root / "tests/fixtures/tiny/reads.fna",
                               self.project_root / "examples/tiny/reads_source.fna")
            demo_reads = next((path for path in demo_candidates if path.is_file()), None)
            demo_ids = {"tiny-monolithic", "tiny-two", "tiny-three",
                        "tiny-monolithic-replay-v1", "tiny-two-replay-v1", "tiny-three-replay-v1",
                        "tiny-native-wsl-monolithic", "tiny-native-wsl-two", "tiny-native-wsl-three"}
            if Path(payload).name in demo_ids and not self.input1.get() and demo_reads is not None:
                self.input1.set(str(demo_reads))
            self.status.set(t("Database installed: ") + str(payload))
        elif kind == "control_comparison":
            self._show_control_comparison(payload)
        elif kind == "export":
            self.status.set(t("Full table saved: ") + str(payload))
        elif kind == "saved":
            self.status.set(t("Results and run log saved: {path}", path=payload))
            self._saved_after_run = True
        elif kind == "not_saved":
            self._saved_after_run = False
        elif kind == "save_failed":
            self._saved_after_run = False  # the status said «the result is saved» right after this box
            messagebox.showerror("MetaPool", t("The analysis finished, but the results folder could not be "
                                               "saved: {error}. The result is open in the Result tab; save it "
                                               "from there.",
                                               error=readable_error(payload)), parent=self.root)
        elif kind == "results_folder":
            self.status.set(t("Results folder saved: ") + str(payload))
            if messagebox.askyesno("MetaPool", t("Results folder saved:\n") + str(payload) + t("\n\nOpen it?"),
                                   parent=self.root):
                open_path(Path(payload))
        elif kind == "wsl_readiness":
            self._wsl_snapshot = dict(payload)
            state = self._wsl_snapshot.get("state")
            text = {
                "not_installed": t("WSL is not installed or not available to this account."),
                "no_distro": t("WSL is installed; there are no Linux distributions yet."),
                "installed": t("WSL is installed. Choose a distribution explicitly to check Linux."),
                "runtime_unavailable": t("Linux through WSL is not available yet. Diagnostics were saved to work/wsl-readiness.json."),
                "ready": t("The selected Linux distribution starts correctly."),
            }.get(state, t("The WSL check did not finish; details were saved to work/wsl-readiness.json."))
            text += t(" The Linux worker is connected.") if self.using_wsl else t(" The Linux worker is not connected yet.")
            self.wsl_info.set(text)
            self.status.set(text)
        elif kind == "package_progress":
            if isinstance(payload, dict):
                self.status.set(i18n.runtime(str(payload.get("message", t("Building database…")))))
                completed, total = payload.get("completed_parts", 0), payload.get("total_parts", 1)
                self.progress.configure(maximum=max(total, 1), value=completed)
                self.progress_text.set(t("Parts: {done} / {total}", done=completed, total=total))
            else:
                self.status.set(i18n.runtime(str(payload)))
        elif kind == "error":
            if getattr(payload, "shutdown_failed", False):
                self._shutdown_started = False
                self._show_window()
            failed_build = getattr(payload, "engine_inspection_build", None)
            if failed_build:
                self._failed_engine_checks[failed_build] = readable_error(payload)
                self._verified_engines.pop(failed_build, None)
                self._describe_engine()
            self.refresh_history()
            record = self._history.get(self._run_id)
            # only of a stop asked for now: the errors of anything done after a stopped job (an export, a
            # database) were shown as calm words in the status line, without their box
            cancelled = isinstance(payload, ProcessCancelled) or (
                self._stop_requested.is_set() and record is not None and record.get("state") == "cancelled")
            self.status.set(readable_error(payload) if cancelled else t("Action not completed: ") + readable_error(payload))
            self._failed = not cancelled
            form = getattr(self, "_comparison_form", None)
            if form is not None and form.get("pending"):  # the sample comparison says it failed too
                form["pending"] = False
                if form["dialog"].winfo_exists():
                    form["note"].set(t("Action not completed: ") + readable_error(payload))
            shown = self._asked_by is not None and self._asked_by.failed(payload)       # these dialogs say their own errors
            # while it closes too, if it is still seen: an export that failed just then would be lost without a word
            if (not self._closing or self.root.winfo_viewable()) and not cancelled and not shown:
                messagebox.showerror(t("MetaPool: action not completed"), readable_error(payload), parent=self.root)
        elif kind == "idle":
            # idle precedes thread termination by only a few instructions.
            if self._worker:
                self._worker.join(timeout=10)       # on a loaded PC too: what comes next starts a thread of its own
            window, self._asked_by = self._asked_by, None       # before the buttons are painted, which may let in the click that starts another request
            self._operation_scope = None
            self._set_busy(False)
            self._turn_note = None
            self.refresh_history()
            if self._closing:
                self._finish_close()
            elif self._connect_again:
                self._connect_again = False
                self.connect_wsl()
            pending, self._pending_turns = getattr(self, "_pending_turns", None), None
            if pending is not None and not self._closing:
                self._confirm_turns(*pending)   # the plan, for the user to confirm
            if window is not None:
                window.idle()                   # its request has ended; also while this window closes, which another start may still keep open

    def _say_failed(self, text: str) -> None:
        """In the bar, in red until something else is started."""
        self.status.set(text)
        self._failed = True
        self._show_state()

    def close(self) -> None:
        if self.busy and not self._connecting and not self._shutdown_started:
            prompt = (t("Stop the database build and close MetaPool?") if self._operation_scope == "database" else
                      t("Stop the trimming and close MetaPool?") if self._operation_scope == "trim" else
                      t("Stop the job and close MetaPool after saving a checkpoint?"))
            if not messagebox.askyesno(t("A job is running"), prompt,
                                       parent=self.root):
                return
            if self.busy:           # the work may have ended while the question stood there
                self._closing = True
                self.cancel()
                return
        self._closing = True
        if self.busy:
            self.root.withdraw()        # Linux is being connected, or left: the end of it ends the program
        else:
            self._finish_close()

    def _finish_close(self) -> None:
        if self._wsl_controller is None:
            self._destroy()
        elif not self._shutdown_started:
            self._shutdown_started = True
            self.root.withdraw()        # leaving Linux takes a second or more: not in sight of the user
            def action():
                try:
                    self._wsl_controller.close()
                except Exception as error:
                    error.shutdown_failed = True
                    raise
            self._background(action, "worker_closed")

    def _destroy(self) -> None:
        if self._poll_id:
            self.root.after_cancel(self._poll_id)
        self._closed = True
        self.root.destroy()


def main(project_root: str | Path | None = None) -> int:
    """Entry point used by pythonw launcher and installed console script."""
    if project_root is None:
        source_root = Path(__file__).resolve().parents[3]
        if os.environ.get("METAPOOL_HOME"):
            project_root = Path(os.environ["METAPOOL_HOME"])
        elif (source_root / "source-lock.json").is_file():
            project_root = source_root
        elif (Path.cwd() / "source-lock.json").is_file():
            project_root = Path.cwd()
        else:
            project_root = Path.home() / "MetaPool"
    project_root = io_path(project_root).resolve()
    # seen at once; Linux is connected in sight of the user, who can fill in the form meanwhile.
    return start.run(project_root, lambda root: MetaPoolApp(root, project_root))
