"""A Krona chart with a note of its own (every chart).

The window opens a copy of the chart with one box in the corner: what the chart
shows — the sample, the database, the mode, the time, the counts — and, for samples
cleaned by MetaCleaner, how many reads (pairs) were removed as host before the
analysis. The chart itself is not changed; the copy is written beside the window's
working files, never into a results folder (those files are pinned by SHA-256).
A chart larger than NOTE_LIMIT_BYTES opens as it is: copying it would cost more
than the note is worth.

Krona draws its circle in the middle, as large as the window lets it: where the box
would lie on it, the box starts folded to its first line, which has room under the
circle; a click unfolds it.
"""

from __future__ import annotations

import html
from pathlib import Path

from metapool.results import look

NOTE_ID = "metacleaner-note"      # the id is kept, where the box was MetaCleaner's only
NOTE_LIMIT_BYTES = 128 * 1024 * 1024
COPIES = 20                       # charts opened lately; the copies of older ones go
# Folded when the box's nearest point is within the circle and its labels (0.42 of the window's smaller side, 40 more).
FOLD = ("(function(){var n=document.getElementById('" + NOTE_ID + "'),b=n.getBoundingClientRect(),"
        "x=Math.max(0,b.left-innerWidth/2),y=Math.max(0,b.top-innerHeight/2),"
        "r=0.42*Math.min(innerWidth,innerHeight)+40;if(r*r>x*x+y*y)n.open=false})()")


def cleaning_totals(cleaning: list[dict | None] | None, number: int | None) -> dict | None:
    """Removed/before/kept of sample `number` (1-based) or of all samples (None); None when any
    sample involved was not cleaned by MetaCleaner (a mixed total would mean nothing). `trimmed`: how many of the
    cleaned reads a trimming left out then; `kept` is what came through both."""
    if not cleaning:
        return None
    chosen = cleaning if number is None else cleaning[number - 1:number]
    if not chosen or any(entry is None for entry in chosen):
        return None
    return {"before": sum(entry["records_before"] for entry in chosen),
            "removed": sum(entry["removed"] for entry in chosen),
            "kept": sum(entry.get("kept_after_trimming", entry["kept"]) for entry in chosen),
            "trimmed": sum(entry["kept"] - entry.get("kept_after_trimming", entry["kept"]) for entry in chosen),
            "paired": bool(chosen[0].get("paired"))}


def krona_with_note(source: str | Path, destination: str | Path, note: str, *, title: str = "MetaPool") -> Path:
    """Copy of the Krona chart `source` with `note` (plain text) in a fixed box, bottom right: its first line beside
    the title, and the others under it, which a click folds away."""
    text = Path(source).read_text(encoding="utf-8")
    first, *others = [html.escape(line) for line in str(note).splitlines()] or [""]
    colours = look.LIGHT        # a Krona chart is always light
    head, rest = f"<b>{html.escape(title)}</b>" + (", " + first if first else ""), "<br>".join(others)
    box = (f'<style>#{NOTE_ID}{{position:fixed;right:16px;bottom:16px;z-index:1000;box-sizing:border-box;'
           f'max-width:min(490px,calc(100vw - 32px));padding:7px 14px;background:{colours["surface"]};'
           f'border:1px solid {colours["axis"]};font:13px/1.45 {look.FONT};color:{colours["ink"]};'
           'box-shadow:0 1px 4px rgba(0,0,0,.2)}'
           f'#{NOTE_ID}>summary{{cursor:pointer}}'
           f'#{NOTE_ID}:not([open])>summary{{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}</style>'
           f'<details id="{NOTE_ID}" open><summary>{head}</summary>{rest}</details><script>{FOLD}</script>')
    end = text.rfind("</body>")  # as Krona writes it
    text = text[:end] + box + text[end:] if end >= 0 else text + box
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(text, encoding="utf-8")
    return destination


def keep_newest(folder: str | Path, count: int = COPIES) -> None:
    """Delete all but the newest copies: each is for the browser only, and every chart opened adds one."""
    try:
        copies = sorted(Path(folder).glob("*.html"), key=lambda path: path.stat().st_mtime, reverse=True)
        for old in copies[count:]:
            old.unlink()
    except OSError:
        pass      # another window at the same folder, or a file in use: the next chart tries again
