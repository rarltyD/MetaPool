"""trimming.html: what came of the trimming, one page for a browser, without the internet.

A table of the samples, and of each the mean quality of its letters along the read, before and after. (The page fastp draws
itself takes its script from the Internet, so it is not kept; its numbers are, in <label>.fastp.json.)
"""

from __future__ import annotations

from collections.abc import Callable
import html
import shlex

from metapool.core.words import Text, number
from metapool.gui.i18n import percent
from metapool.results import look
from metapool.trim.trim import adapters_named

# why a read was left out, as fastp's record calls it -> for people (what our settings can leave out)
REASONS = {"too_short": "Too short", "low_quality": "Too many poor letters", "too_many_N": "Too many N", "adapter_dimer": "Nothing but the adapter"}
CITED = "Chen S. (2025) fastp 1.0. iMeta 4(5):e70078. doi:10.1002/imt2.70078"
WIDE, HIGH, LEFT, BELOW, MOST = 470, 150, 30, 22, 42     # of a chart, in dots; the highest quality drawn
STYLE = look.AS_BROWSER + look.BASE + """.scroll{overflow:auto}
td.n,th.n{text-align:right}
td.n{white-space:nowrap}
th{vertical-align:bottom}
.charts{display:flex;flex-wrap:wrap;gap:8px 26px}
.charts figure{margin:0}
figcaption{font-size:13px;color:var(--ink2)}
svg{display:block}
svg text{font:12px "Segoe UI",system-ui,-apple-system,Roboto,sans-serif;fill:var(--ink2);font-variant-numeric:tabular-nums}
.was{fill:none;stroke:var(--axis);stroke-width:2}
.now{fill:none;stroke:var(--bar);stroke-width:2}
.rule{stroke:var(--line)}
.legend{display:flex;flex-wrap:wrap;gap:4px 16px;margin:0 0 10px;font-size:13px;color:var(--ink2)}
.legend span{display:inline-flex;align-items:center;gap:6px}
details{margin:10px 0 0}
summary{cursor:pointer;color:var(--accent)}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px;margin:6px 0}
"""


Curves = list[tuple[list[float], list[float]]]       # of R1, and of R2 if there is one: the mean quality at every place, before and after


def curves(own: dict) -> Curves:
    """What the page draws of a sample, out of fastp's record of it."""
    found = [tuple(own.get(f"{mate}_{when}_filtering", {}).get("quality_curves", {}).get("mean", []) for when in ("before", "after")) for mate in ("read1", "read2")]
    return [(before, after) for before, after in found if before]


def page(record: dict, drawn: list[Curves], language: str = "en") -> str:
    """`drawn`: the curves of every sample of the record, in its order."""
    def shown(text: str, /, **values) -> str:
        return Text(text, **values).shown(language)

    def say(text: str, /, **values) -> str:
        return html.escape(shown(text, **values))

    def count(value: float, digits: int = 0) -> str:
        return html.escape(number(value, digits, language))

    def share(part: float, whole: float, digits: int = 1) -> str:
        return html.escape(percent(100 * part / whole if whole else 0.0, digits, language))
    samples = record["samples"]
    total = {key: sum(sample[key] for sample in samples) for key in ("records", "kept", "letters_before", "letters_after")}
    paired = bool(samples) and samples[0]["paired"]
    whys = [key for key in REASONS if any(sample["left_out"].get(key) for sample in samples)]
    runs = any(sample["poly_g"] for sample in samples)          # no column for what no sample has
    head = [(say("Sample"), ""), (say("Pairs") if paired else say("Reads"), "n"), (say("Kept"), "n"), (say("Kept, %"), "n"), (say("Letters kept, %"), "n"),
            *((say(REASONS[key]), "n") for key in whys), (say("Adapters"), ""), (say("Reads with an adapter"), "n"), *([(say("Runs of G"), "")] if runs else []),
            (say("Q30 before"), "n"), (say("Q30 after"), "n")]
    rows = []
    for sample in samples:
        reads = sample["records"] * (2 if sample["paired"] else 1)
        rows.append([(html.escape(sample["label"]), ""), (count(sample["records"]), "n"), (count(sample["kept"]), "n"),
                     (share(sample["kept"], sample["records"]), "n"), (share(sample["letters_after"], sample["letters_before"]), "n"),
                     *((count(sample["left_out"].get(key, 0)), "n") for key in whys),
                     (html.escape(adapters_named(sample["adapters"], sample["paired"], shown)), ""),
                     (share(sample["adapter_reads"], reads), "n"), *([(say("cut") if sample["poly_g"] else say("not cut"), "")] if runs else []),
                     (share(sample["q30_before"], 1), "n"), (share(sample["q30_after"], 1), "n")])
    settings = record["settings"]
    tail = (say("Tails are cut where the mean quality of four letters is below {quality}.", quality=settings["tail_quality"]) if settings["tail_quality"] else
            say("Tails are not cut by quality."))
    parts = [f"<h1>{say('Trimmed reads')}</h1>",
             f"<p class=sub>MetaPool {html.escape(record['version'])}, fastp {html.escape(record['fastp']['version'])}, {html.escape(record['started_utc'][:10])}</p>",
             "<div class=numbers>" + "".join(f"<div><b>{value}</b>{title}</div>" for value, title in (
                 (count(len(samples)), say("samples")), (count(total["records"]), say("pairs before") if paired else say("reads before")),
                 (share(total["kept"], total["records"]), say("of them kept")),
                 (share(total["letters_after"], total["letters_before"]), say("of the letters kept")))) + "</div>",
             f"<section><h2>{say('Samples')}</h2><div class=scroll><table><tr>" + "".join(_cell("th", *one) for one in head) + "</tr>" +
             "".join("<tr>" + "".join(_cell("td", *one) for one in row) + "</tr>" for row in rows) + "</table></div>"
             f"<p class=hint>{tail} {say('Reads shorter than {shortest} letters, with more than 40% of letters below Q15 or with more than 5 N are left out; of a pair both reads are.', shortest=settings['shortest'])}</p></section>",
             f"<section><h2>{say('Mean quality along the read')}</h2><div class=legend>{_key('was')}{say('before')}</span>{_key('now')}{say('after')}</span></div>"
             + "".join(_sample(sample, lines, say, open_=len(samples) <= 6) for sample, lines in zip(samples, drawn, strict=True)) + "</section>",
             f"<section><h2>{say('How it was done')}</h2><p>{say('Each sample by one command of fastp. The new files are what this command gives, letter for letter.')}</p>"
             f"<details><summary>{say('Commands')}</summary>" + "".join(
                 "<pre>" + html.escape("".join(shlex.join(["ln", "-s", path, name]) + "\n" for name, path in sample["links"].items()) + sample["command"]) + "</pre>" for sample in samples)
             + f"</details><p class=hint>{html.escape(CITED)}</p></section>"]
    return (f"<!DOCTYPE html>\n<html lang={language}><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{say('Trimmed reads')}</title><style>{STYLE}</style></head><body><main>" + "\n".join(parts) + "</main></body></html>\n")


def _cell(tag: str, text: str, kind: str) -> str:
    return f"<{tag}{f' class={kind}' if kind else ''}>{text}</{tag}>"


def _key(line: str) -> str:
    return f"<span><svg width=22 height=10><line class={line} x1=0 x2=22 y1=5 y2=5></line></svg>"


def _sample(sample: dict, lines: Curves, say: Callable[..., str], *, open_: bool) -> str:
    charts = [f"<figure><figcaption>{title}</figcaption>{_chart(*both)}</figure>" for title, both in zip(("R1", "R2") if sample["paired"] else (say("Reads"),), lines)]
    return f"<details{' open' if open_ else ''}><summary>{html.escape(sample['label'])}</summary><div class=charts>{''.join(charts)}</div></details>"


def _chart(before: list[float], after: list[float]) -> str:
    longest = max(len(before), len(after), 2)

    def line(values: list[float], kind: str) -> str:
        points = " ".join(f"{LEFT + place * (WIDE - LEFT - 6) / (longest - 1):.1f},{_height(value):.1f}" for place, value in enumerate(values))
        return f"<polyline class={kind} points='{points}'></polyline>" if values else ""
    rules = "".join(f"<line class=rule x1={LEFT} x2={WIDE} y1={_height(at):.1f} y2={_height(at):.1f}></line>"
                    f"<text x={LEFT - 6} y={_height(at) + 4:.1f} text-anchor=end>{at}</text>" for at in (0, 10, 20, 30, 40))
    places = [1, *range(50, longest - 12, 50), longest]
    marks = "".join(f"<text x={LEFT + (place - 1) * (WIDE - LEFT - 6) / (longest - 1):.1f} y={HIGH + BELOW - 6} text-anchor={'end' if place == longest else 'middle'}>"
                    f"{place}</text>" for place in places)
    return f"<svg width={WIDE} height={HIGH + BELOW} viewBox='0 0 {WIDE} {HIGH + BELOW}'>{rules}{marks}{line(before, 'was')}{line(after, 'now')}</svg>"


def _height(quality: float) -> float:
    return HIGH - min(quality, MOST) * (HIGH - 8) / MOST
