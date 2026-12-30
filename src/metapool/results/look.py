"""How the pages of a result look: report.html of MetaPool and of MetaGenus, the comparison of samples.

The same as the windows (gui/theme.py): a quiet ground, blocks with a band for their title, one green for what is chosen.
The colours are the windows' own, written here once more because Linux builds these pages without Tk; a unit test keeps
the two alike. A page is one file: no fonts, scripts or pictures from anywhere else.
"""

from __future__ import annotations

# name in the style of a page -> name in theme.PALETTE
NAMES = {"page": "page", "surface": "card", "head": "head", "frame": "line", "line": "nav_hover", "axis": "field_line", "ink": "text",
         "ink2": "muted", "accent": "soft_text", "chosen": "select", "stripe": "stripe", "hover": "button_hover", "bar": "bar"}
LIGHT = {"page": "#f6f7f5", "surface": "#ffffff", "head": "#e4e9e1", "frame": "#c6cdc2", "line": "#dde3da", "axis": "#a9b2a5", "ink": "#1a1f1b",
         "ink2": "#535b52", "accent": "#1c5a35", "chosen": "#d6e9dc", "stripe": "#f8f9f7", "hover": "#eef3ec", "bar": "#549c73"}
DARK = {"page": "#121514", "surface": "#1c201e", "head": "#2b322e", "frame": "#414a44", "line": "#242a27", "axis": "#5d6861", "ink": "#e7ebe5",
        "ink2": "#a9b2a8", "accent": "#9fdab4", "chosen": "#28472f", "stripe": "#212623", "hover": "#3f4842", "bar": "#3f9465"}
FONT = '"Segoe UI",system-ui,-apple-system,Roboto,sans-serif'


def colours(look: dict[str, str]) -> str:
    return ";".join(f"--{name}:{colour}" for name, colour in look.items())


# A page that is always light says so itself; the others follow the browser.
ALWAYS_LIGHT = f":root{{color-scheme:light;{colours(LIGHT)};--note:#fdf3dc;--note-line:#dcbf7a}}\n"
AS_BROWSER = ALWAYS_LIGHT + ("@media (prefers-color-scheme:dark){:root{color-scheme:dark;" + colours(DARK) +
                             ";--note:#38301c;--note-line:#6f5c2c}}\n")
BASE = f"""*{{box-sizing:border-box}}
body{{margin:0;background:var(--page);color:var(--ink);font:14px/1.5 {FONT}}}
main{{max-width:1120px;margin:0 auto;padding:22px 16px 40px}}
h1{{font-size:21px;font-weight:600;margin:0;overflow-wrap:anywhere}}
section{{background:var(--surface);border:1px solid var(--frame);margin:14px 0;padding:0 14px 14px}}
h2{{font-size:15px;font-weight:600;margin:0 -14px 12px;padding:7px 14px;background:var(--head);border-bottom:1px solid var(--frame)}}
p{{margin:4px 0 10px;max-width:90ch}}
a{{color:var(--accent)}}
.sub,.hint{{color:var(--ink2)}}
.hint{{font-size:13px}}
.numbers{{display:flex;flex-wrap:wrap;gap:8px 0;background:var(--surface);border:1px solid var(--frame);margin:14px 0;padding:9px 0 10px}}
.numbers>div{{padding:0 22px 0 14px;border-left:1px solid var(--frame);color:var(--ink2);font-size:13px}}
.numbers>div:first-child{{border-left:0}}
.numbers b{{display:block;font-size:18px;font-weight:600;line-height:1.35;color:var(--ink)}}
.note{{background:var(--note);border:1px solid var(--note-line);margin:14px 0;padding:8px 14px}}
.note p{{margin:4px 0;max-width:none}}
table{{border-collapse:collapse;font-variant-numeric:tabular-nums}}
th,td{{text-align:left;padding:5px 10px;border-bottom:1px solid var(--line);vertical-align:top}}
th{{color:var(--ink2);font-weight:400;background:var(--stripe);border-bottom-color:var(--frame)}}
"""
