"""«Debug…» (History tab): what analyses leave on MetaPool's Linux disk, deleting what is no longer
needed, and compacting the disk so that the Windows drive gets the space back.

The worker surveys and deletes (runtime/cleanup.py says what may go and what never does: a running analysis,
a completed analysis's results, databases and program files stay); this window shows the survey, asks before
anything is deleted and says what was freed. Space freed inside Linux reaches the Windows drive only once
the disk's file is compacted (platform/compact.py): that stops every WSL system and asks Windows for
administrator rights, and the window connects to Linux again afterwards."""
from __future__ import annotations

import tkinter as tk
from tkinter import font as tkfont, messagebox, ttk

from metapool.gui import i18n, smooth, theme, widgets
from metapool.gui.i18n import t
from metapool.gui.theme import px
from metapool.platform import native
from metapool.platform.process import ProcessCancelled

GIB = 1024 ** 3
MIB = 1024 ** 2


def size_text(value) -> str:
    if value is None:
        return "?"
    return i18n.number(value / GIB, 1) + " GiB" if value >= GIB // 10 else i18n.number(value / MIB) + " MiB"


def _state(item: dict) -> str:
    from metapool.gui.app import history_state_label
    note = item.get("note")
    if note == "being created":
        return t("Being created")
    if note == "damaged":
        return t("Damaged: cannot be read")
    if note == "no configuration":
        return t("Job folder without its configuration")
    if note == "work folder without its job":
        return t("Work folder without its job")
    if note == "has results":       # a certificate of complete results, though its state says otherwise
        return t("Has finished results: not deleted here")
    if item.get("kind") == "running":
        return t("Running")
    return history_state_label({"state": item.get("state"), "can_resume": item.get("kind") != "running"}, active=False)


def rows(survey: dict) -> list[dict]:
    """The survey as the window lists it: one row per thing that can be deleted (`action`: what the worker
    is asked to do with it) or that is kept now (`action` None), each in its group."""
    from metapool.gui.app import history_mode, history_started
    found = []
    for item in survey.get("items", []):
        kind, run_id = item["kind"], item["id"]
        row = {"iid": "job:" + run_id, "name": run_id, "started": history_started(run_id),
               "mode": history_mode(item), "samples": str(item.get("samples") or ""), "state": _state(item),
               "bytes": item["bytes"], "detail": i18n.runtime(item["error"]) if item.get("error") else ""}
        if kind == "unfinished":
            row.update(group="unfinished", action=("runs", run_id))
        elif kind == "leftover":
            row.update(group="leftover", action=("runs", run_id))
        elif kind in {"finished", "released"}:
            if not item["bytes"]:
                continue        # nothing left to free
            row.update(group="finished", action=("finished", run_id),
                       detail=t("Its results ({size}) stay in Linux and open as before.",
                                size=size_text(item.get("results_bytes"))))
        else:
            row.update(group="kept", action=None)
        found.append(row)
    for runtime in survey.get("runtimes", []):
        name = f"V{runtime['number']}"
        databases = ", ".join(runtime.get("databases") or ())
        row = {"iid": f"runtime:{runtime['number']}", "name": name, "started": "", "mode": "", "samples": "",
               "state": t("{unfinished} unfinished and {finished} finished analyses",
                          unfinished=runtime.get("unfinished", 0), finished=runtime.get("finished", 0)),
               "bytes": runtime["bytes"],
               "detail": (t("Its databases stay: {names}.", names=databases) if databases
                          else t("It has no databases."))}
        if runtime.get("in_use"):
            row.update(group="kept", action=None, state=t("A MetaPool window is connected to it"))
        elif runtime.get("newer"):
            row.update(group="kept", action=None, state=t("Newer than this MetaPool: delete from there"))
        elif runtime["bytes"]:
            row.update(group="runtimes", action=("runtimes", runtime["number"]))
        else:
            continue
        found.append(row)
    imports = survey.get("imports") or {}
    if imports.get("free_bytes"):
        found.append({"iid": "imports", "name": t("Copies of reads"), "started": "", "mode": "", "samples": "",
                      "state": t("No unfinished analysis needs them"), "bytes": imports["free_bytes"],
                      "detail": t("MetaPool copies reads into Linux for an analysis; these copies are no longer "
                                  "needed (otherwise deleted a day after their last use)."),
                      "group": "other", "action": ("imports",)})
    elif imports.get("free_bytes") is None and imports.get("bytes"):
        found.append({"iid": "imports", "name": t("Copies of reads"), "started": "", "mode": "", "samples": "",
                      "state": t("Kept: a job cannot be read"), "bytes": imports["bytes"],
                      "detail": i18n.runtime("A job of this runtime cannot be read, so no copy of reads is deleted; "
                                             "delete that job first"),
                      "group": "kept", "action": None})
    if survey.get("trash_bytes"):
        found.append({"iid": "trash", "name": t("Deletions cut short"), "started": "", "mode": "", "samples": "",
                      "state": "", "bytes": survey["trash_bytes"],
                      "detail": t("What an earlier deletion left when it was interrupted."),
                      "group": "other", "action": ("trash",)})
    return found


def headline(survey: dict) -> str:
    disk = survey.get("disk") or {}
    used, free = size_text(disk.get("linux_used")), size_text(disk.get("linux_free"))
    if native.HERE:
        return t("MetaPool's disk: {used} used, {free} free.", used=used, free=free)
    if disk.get("disk_bytes") is None or disk.get("windows_free") is None:
        return t("Linux uses {used}; {free} is free inside Linux. The Windows drive of the Linux disk was not found, "
                 "so its free space is not shown.", used=used, free=free)
    return t("The Linux disk's file takes {file} on drive {drive}, which has {windows} free; Linux uses {used} of it. "
             "Compacting the disk would give the drive back about {back}.", file=size_text(disk["disk_bytes"]), drive=disk.get("drive") or "?",
             windows=size_text(disk["windows_free"]), used=used, back=size_text(disk.get("compactable")))


def confirmation(picked: list[dict], drive: str) -> str:
    """What deleting `picked` does, in the words the window asks with."""
    def total(group):
        chosen = [row for row in picked if row["group"] == group]
        return len(chosen), size_text(sum(row["bytes"] for row in chosen))
    lines = []
    count, size = total("unfinished")
    leftovers, leftover_size = total("leftover")
    if count:
        lines.append(t("• {count} unfinished analyses ({size}): they leave the job list;", count=count, size=size))
    if leftovers:
        lines.append(t("• {count} leftovers ({size});", count=leftovers, size=leftover_size))
    count, size = total("finished")
    if count:
        lines.append(t("• the working files of {count} finished analyses ({size}): their results stay and open "
                       "as before;", count=count, size=size))
    runtimes = [row for row in picked if row["group"] == "runtimes"]
    if runtimes:
        lines.append(t("• the analyses of the older versions {names} ({size}): their databases and programs stay;",
                       names=", ".join(row["name"] for row in runtimes),
                       size=size_text(sum(row["bytes"] for row in runtimes))))
    for row in picked:
        if row["iid"] == "imports":
            lines.append(t("• copies of reads that no unfinished analysis needs ({size});", size=size_text(row["bytes"])))
        elif row["iid"] == "trash":
            lines.append(t("• what interrupted deletions left ({size});", size=size_text(row["bytes"])))
    return "\n".join([t("Delete for good:")] + lines + [
        "", t("This cannot be undone.") if native.HERE else
        t("This cannot be undone. The space reaches drive {drive} only after the Linux disk is compacted.",
          drive=drive)])


def outcome(answer: dict) -> str:
    """What a deletion freed and what it did not delete, for the window."""
    def label(item):
        if item == "imports":
            return t("Copies of reads")
        if item == "trash":
            return t("Deletions cut short")
        if item.startswith("runtime-v"):
            return "V" + item[len("runtime-v"):]
        return item
    text = t("Freed {size}.", size=size_text(answer.get("freed_bytes", 0)))
    failed = answer.get("failed") or []
    if failed:
        text += " " + t("Not deleted:") + " " + "; ".join(
            f"{label(item['item'])}: {i18n.runtime(str(item.get('error', '')))}" for item in failed)
    if answer.get("stopped"):
        text += " " + t("Stopped: the rest was kept.")
    return text


class DebugWindow:
    """The «Debug…» dialog. Every request runs through the main window's background task (one at a time, its
    Stop); the main window hands the answers (app._handle_event: debug_*, error, idle) to the window that
    started the request (app._debug_owner), never to one opened since."""

    GROUPS = ("unfinished", "finished", "leftover", "runtimes", "other", "kept")

    def __init__(self, app):
        self.app = app
        self.pending = None           # the request this window started and is waiting for
        self.after = None             # what to do once that request has ended
        self.survey = None
        self.by_iid = {}
        dialog = self.dialog = smooth.dialog(app.root, t("Debug: MetaPool's Linux disk"), grab=True)
        dialog.protocol("WM_DELETE_WINDOW", self.close)
        frame = ttk.Frame(dialog, padding=px(18))
        frame.pack(fill="both", expand=True)
        left, _, right, _ = smooth.screen(dialog.master, dialog.master.winfo_rootx(), dialog.master.winfo_rooty())
        room = min(px(1290), right - left - 100)        # for the table; the texts are a little narrower
        words = min(px(1120), room)
        self.headline = tk.StringVar(value=t("Looking at what analyses keep on the Linux disk…"))
        ttk.Label(frame, textvariable=self.headline, wraplength=words, justify="left").pack(anchor="w")
        self.warning = tk.StringVar()
        ttk.Label(frame, textvariable=self.warning, style="Muted.TLabel", wraplength=words,
                  justify="left").pack(anchor="w", pady=px(4, 0))
        table, tree = widgets.framed(frame, columns=("started", "mode", "samples", "state", "size"), show="tree headings",
                                     height=16, selectmode="extended")
        self.tree = tree
        table.pack(fill="both", expand=True, pady=px(8, 0))
        for column, title, width in (("#0", t("What"), room - px(730)), ("started", t("Started"), px(120)), ("mode", t("Mode"), px(150)),
                                     ("samples", t("Number of samples"), px(90)), ("state", t("State"), px(290)), ("size", t("Size"), px(80))):
            tree.heading(column, text=title)
            tree.column(column, width=width, minwidth=px(60), stretch=column in {"#0", "state"},
                        anchor="e" if column in {"samples", "size"} else "w")
        widgets.align(tree)
        theme.tag(tree, "kept", foreground="muted")
        tree.bind("<<TreeviewSelect>>", lambda _: self._selected())
        self.detail = tk.StringVar(value=t("Select what to delete; selecting a group selects everything in it."))
        ttk.Label(frame, textvariable=self.detail, wraplength=words, justify="left").pack(anchor="w", pady=px(6, 0))
        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=px(8, 0))
        self.delete_button = ttk.Button(buttons, text=t("Delete selected…"), style="Accent.TButton", command=self.delete)
        self.delete_button.pack(side="left")
        self.compact_button = ttk.Button(buttons, text=t("Compact the Linux disk…"), command=self.compact)
        if not native.HERE:         # the disk of a computer's own Linux is no file on a Windows drive
            self.compact_button.pack(side="left", padx=px(8, 0))
        self.refresh_button = ttk.Button(buttons, text=t("Refresh"), command=self.refresh)
        self.refresh_button.pack(side="left", padx=px(8, 0))
        self.stop_button = ttk.Button(buttons, text=t("Stop"), command=self.app.cancel)
        self.stop_button.pack(side="left", padx=px(8, 0))
        ttk.Button(buttons, text=t("Close"), command=self.close).pack(side="right")
        self.note = tk.StringVar()
        ttk.Label(frame, textvariable=self.note, wraplength=words, justify="left").pack(anchor="w", pady=px(8, 0))
        self.refresh()

    # --- the main window's events ---------------------------------------------------------------------

    def exists(self) -> bool:
        try:
            return bool(self.dialog.winfo_exists())
        except tk.TclError:
            return False

    def handle(self, kind: str, payload) -> None:
        if not self.exists():
            return
        if kind == "debug_survey":
            self.show(payload)
        elif kind == "debug_cleanup":
            self.note.set(outcome(payload))
        elif kind == "debug_compact":
            before, after = payload["before"], payload["after"]
            self.note.set(t("Compacted: the Linux disk's file went from {before} to {after}; drive {drive} has "
                            "{free} free (it had {had}).", before=size_text(before["disk_bytes"]),
                            after=size_text(after["disk_bytes"]), drive=after.get("drive") or "?",
                            free=size_text(after["drive_free"]), had=size_text(before["drive_free"])))

    def failed(self, error) -> bool:
        """An error of a request this window started: said here (True), not in a box of the main window."""
        if self.pending is None or not self.exists():
            return False
        from metapool.gui.app import readable_error
        if isinstance(error, ProcessCancelled):
            self.note.set(t("Stopped."))
        else:
            self.note.set(t("Action not completed: ") + readable_error(error))
        return True

    def idle(self) -> None:
        if self.pending is None:
            return
        self.pending = None
        follow, self.after = self.after, None
        if not self.exists():
            return
        self._buttons()
        if follow is not None:
            self.dialog.after(10, follow)

    # --- requests -------------------------------------------------------------------------------------

    def _start(self, name, action, kind, *, cancellable) -> bool:
        if self.app.busy or self.pending is not None:
            self.note.set(t("Wait until the current action ends."))
            return False
        self.pending = name
        self.app._debug_owner = self        # its answers come back here, even if this window is closed
        self.app._background(action, kind, cancellable=cancellable, scope="debug")
        self._buttons()
        return True

    def refresh(self) -> None:
        controller = self.app.controller
        if self._start("survey", controller.cleanup_survey, "debug_survey", cancellable=True):
            self.headline.set(t("Looking at what analyses keep on the Linux disk…"))

    def delete(self) -> None:
        picked = self._picked()
        if not picked:
            self.note.set(t("Select what to delete first."))
            return
        drive = ((self.survey or {}).get("disk") or {}).get("drive") or "?"
        if not messagebox.askyesno(t("Delete for good?"), confirmation(picked, drive), parent=self.dialog,
                                   icon="warning", default="no"):
            return
        actions = [row["action"] for row in picked]
        request = {"runs": [action[1] for action in actions if action[0] == "runs"],
                   "finished": [action[1] for action in actions if action[0] == "finished"],
                   "runtimes": [action[1] for action in actions if action[0] == "runtimes"],
                   "imports": ("imports",) in actions, "trash": ("trash",) in actions}
        controller = self.app.controller
        if self._start("cleanup", lambda: controller.cleanup(**request), "debug_cleanup", cancellable=True):
            self.after = self.refresh
            self.note.set(t("Deleting…"))

    def compact(self) -> None:
        disk = (self.survey or {}).get("disk") or {}
        drive = disk.get("drive") or "?"
        # The survey has just said that something else in this Linux is at work. Stopping every WSL system
        # would end it, so the question names it instead of leaving the user to remember.
        running = (t("Something is running in Linux now (another MetaPool window, the command line or a "
                     "database build): stopping WSL ends it, and what it has not finished is lost.") + "\n\n"
                   if (self.survey or {}).get("others_running") else "")
        if not messagebox.askyesno(
                t("Compact the Linux disk?"),
                running + t("Compacting gives drive {drive} back the space Linux no longer uses: about {size}.\n\nMetaPool "
                  "disconnects from Linux, and every WSL system is stopped (wsl --shutdown): close MetaCleaner, "
                  "Linux terminals and other programs that use WSL first. A large disk takes up to an hour; "
                  "MetaPool waits, then connects to Linux again. Nothing inside Linux is changed.\n\nCompact now?", drive=drive, size=size_text(disk.get("compactable"))),
                parent=self.dialog, icon="warning", default="no"):
            return
        controller = self.app.controller
        distribution, workdir = controller.config["distribution"], self.app.project_root / "work" / "compact"

        def action():
            from metapool.platform import compact
            found = compact.registered_disk(distribution)
            if found is None:
                raise compact.CompactError(compact.NOT_FOUND.format(name=distribution))
            controller.close()          # the worker must let go of the disk; every WSL system stops next
            return compact.compact(found, workdir=workdir)

        if self._start("compact", action, "debug_compact", cancellable=False):
            self.after = self._reconnect
            self.note.set(t("Compacting the Linux disk… This can take up to an hour. If Windows asks for administrator "
                            "rights, allow them."))

    def _reconnect(self) -> None:
        """After a compaction (or an attempt) the worker is gone: the main window connects again."""
        if self.app.busy:
            return
        self.pending, self.after = "connect", self.refresh
        self.app._debug_owner = self
        self.app.connect_wsl()
        if not self.app.busy:          # nothing was started (connect_wsl refused)
            self.pending, self.after = None, None
            self.app._debug_owner = None
        self._buttons()

    def close(self) -> None:
        if self.pending is not None and self.pending != "survey":
            self.note.set(t("Wait until the current action ends."))
            return
        if self.pending == "survey":
            self.app.cancel()
        self.app._debug = None
        try:
            self.dialog.grab_release()
        except tk.TclError:
            pass
        self.dialog.destroy()

    # --- the list -------------------------------------------------------------------------------------

    def show(self, survey: dict) -> None:
        self.survey = survey
        self.headline.set(headline(survey))
        warnings = []
        if survey.get("others_running"):
            warnings.append(t("Another MetaPool window, the command line or a database build is running: copies "
                              "of reads and the analyses of other versions are not deleted until it ends."))
        if survey.get("more"):
            warnings.append(t("{count} older jobs are not listed; delete some of these, then refresh.",
                              count=survey["more"]))
        self.warning.set(" ".join(warnings))
        tree = self.tree
        tree.delete(*tree.get_children())
        self.by_iid = {}
        listed = rows(survey)
        titles = {"unfinished": t("Unfinished analyses: deleted whole"),
                  "finished": t("Finished analyses: working files (the results stay)"),
                  "leftover": t("Leftovers"),
                  "runtimes": t("Older MetaPool versions: their analyses (databases stay)"),
                  "other": t("Copies of reads and interrupted deletions"),
                  "kept": t("Not deleted now")}
        for group in self.GROUPS:
            members = [row for row in listed if row["group"] == group]
            if not members:
                continue
            total = sum(row["bytes"] for row in members) if group != "kept" else None
            # how many it holds goes with its title: the column «Number of samples» is the jobs' own
            tree.insert("", "end", iid="group:" + group, text=f"{titles[group]} ({len(members)})",
                        open=group != "kept", values=("", "", "", "", size_text(total) if total is not None else ""),
                        tags=("kept",) if group == "kept" else ())
            for row in members:
                self.by_iid[row["iid"]] = row
                tree.insert("group:" + group, "end", iid=row["iid"], text=row["name"],
                            values=(row["started"], row["mode"], row["samples"], row["state"], size_text(row["bytes"])),
                            tags=("kept",) if row["action"] is None else ())
        if not listed:
            self.detail.set(t("Nothing to delete: the Linux disk holds no unfinished analyses, working files or "
                              "old versions' analyses."))
        else:
            self.detail.set(t("Select what to delete; selecting a group selects everything in it."))
        self._fit()
        self._buttons()

    def _fit(self) -> None:
        """Each column as wide as its texts, which are of another length in every language; when that is too much for the
        table, the state gives way (the line under the table says all of the chosen row)."""
        tree, style = self.tree, ttk.Style(self.tree)
        indent = int(str(style.lookup("Treeview", "indent")))
        plain, title = (tkfont.Font(root=tree, font=style.lookup(name, "font") or "TkDefaultFont") for name in ("Treeview", "Treeview.Heading"))
        rows = [(row, depth) for group in tree.get_children() for row, depth in ((group, 1), *((one, 2) for one in tree.get_children(group)))]
        needed = {"#0": max([plain.measure(tree.item(row, "text")) + depth * indent for row, depth in rows], default=0)}
        for column in tree["columns"]:
            needed[column] = max([plain.measure(tree.set(row, column)) for row, _ in rows], default=0)
        for column, width in needed.items():
            needed[column] = max(width, title.measure(tree.heading(column, "text"))) + theme.cell() + 8
        room = sum(tree.column(column, "width") for column in needed)
        needed["state"] = max(px(120), room - sum(width for column, width in needed.items() if column != "state"))
        for column, width in needed.items():
            tree.column(column, width=width)

    def _picked(self) -> list[dict]:
        chosen, seen = [], set()
        for iid in self.tree.selection():
            members = self.tree.get_children(iid) if iid.startswith("group:") else (iid,)
            for member in members:
                row = self.by_iid.get(member)
                if row is not None and row["action"] is not None and member not in seen:
                    seen.add(member)
                    chosen.append(row)
        return chosen

    def _selected(self) -> None:
        picked = self._picked()
        row = self.by_iid.get(self.tree.focus())
        detail = ""
        if row is not None:      # the whole of what its columns may cut short
            detail = row["name"] + (" — " + row["state"] if row["state"] else "")
            if row["action"] is None:
                detail += ": " + t("not deleted now")
            if row["detail"]:
                detail += ". " + row["detail"]
        if picked:
            detail = t("Selected: {count}, {size}.", count=len(picked),
                       size=size_text(sum(item["bytes"] for item in picked))) + (" " + detail if detail else "")
        self.detail.set(detail or t("Select what to delete; selecting a group selects everything in it."))
        self._buttons()

    def _buttons(self) -> None:
        if not self.exists():
            return
        idle = self.pending is None and not self.app.busy
        self.delete_button.state(["!disabled"] if idle and self._picked() else ["disabled"])
        self.compact_button.state(["!disabled"] if idle and self.survey is not None else ["disabled"])
        self.refresh_button.state(["!disabled"] if idle else ["disabled"])
        self.stop_button.state(["!disabled"] if self.pending in {"survey", "cleanup"} else ["disabled"])
