"""A sample comparison folder: report.html, krona.html, the table, comparison.json.

The window writes one folder per «Compare» into <MetaPool folder>/MetaPool-comparisons, named
<date>_<time>_<rank>. It never writes into a result: results are pinned by SHA-256 and stay as
they are; their reports are only read. The folder is assembled hidden beside its final name;
comparison.json records the SHA-256 of every file and of every compared report's summary.json;
only then the folder gets its name. An existing folder is never replaced: a numbered name is
chosen instead.

    report.html              what was compared and how, the comparative Krona, the table
    krona.html               the comparative Krona alone, on the whole window
    comparison_<rank>.tsv    the table (compare.write_table); .csv the same with commas
    comparison.json          settings, the compared reports, the SHA-256 of every file
    README.txt               what is where

The report's texts are in the window's language (translate); the files' names and
comparison.json are English.
"""

from __future__ import annotations

from datetime import datetime
import hashlib
import html
import json
import math
from pathlib import Path
import secrets
import shutil
import sqlite3
from typing import Callable

from metapool.core.files import rename_new, with_lock_retry
from metapool.gui.i18n import number, percent, percent_sign
from metapool.core.winpaths import public_path
from metapool.results.compare import CATEGORIES, method_description, write_table
from metapool.results.compare_chart import page
from metapool.results.compare_tree import GROUP_COLOURS, fold_colours, join_trees, read_tree, series_colours

FOLDER = "MetaPool-comparisons"
# the window's names of the categories; gui/app.py shows the same through t().
CATEGORY_LABELS = {"only_sample": "Only in the samples", "enriched": "More in the samples",
                   "enriched_ns": "More in the samples, not significant",
                   "similar": "Similar (possibly from the control)",
                   "depleted_ns": "More in the control, not significant", "depleted": "More in the control",
                   "only_control": "Only in the control", "few_reads": "Too few reads"}
NOTES = (
    "A taxon's angle in the chart is its mean share: each sample weighs the same whatever its number of reads, "
    "and with controls the samples and the controls weigh half each.",
    "Shares are of all reads (pairs) of each analysed file, as in Krona and the report: shares of reads, "
    "not of cells.",
    "In the table viruses are one row at every level, as in kaiju2table; the chart shows their own tree.",
)
FOLD_NOTES = ("Fold difference: the colour is log2 of the mean share in the first group over that in the second, "
              "with half a read added to every count.",
              "A taxon found in one group only is never coloured towards the other group.")
# The settings of a search its answers depend on (the threads are none of them), by the window's names;
# MEM asks only for the first two.
SETTINGS = {"min_length": "Min. length", "seg_filter": "SEG low-complexity filter",
            "min_score": "Min. Greedy score", "mismatches": "Mismatches", "max_evalue": "Max. E-value"}
MEM_SETTINGS = ("min_length", "seg_filter")
UNCHANGED = "Reads and analyses are not changed: finished results are compared."
NOSCRIPT = "The chart and the table need JavaScript; the TSV and CSV tables hold the same data."
COUNTS = ("Only in the samples: {only}; more in the samples: {enriched}; similar: {similar}; more in the control: "
          "{depleted}; only in the control: {control}; too few reads: {few}.")
COUNTS_TESTED = ("Only in the samples: {only}; more in the samples: {enriched} significant, {enriched_ns} not; "
                 "similar: {similar}; more in the control: {depleted} significant, {depleted_ns} not; only in the "
                 "control: {control}; too few reads: {few}.")
METHODS = ("Significance: Welch's t-test on log shares, Benjamini–Hochberg correction (better with three samples "
           "and three controls or more).",
           "One sample or one control: ratio of shares only, no significance test.",
           "No control marked: each sample's share only, without categories.")
# Every text of the chart, the report and its script, in English; the window translates them
# (gui/locales/*.py, test_i18n), the script gets them in its data.
TEXTS = (
    "Sample comparison", "Comparative Krona", "All reads", "Unclassified", "By sample", "Fold difference",
    "Combine replicates (samples against controls)",
    "More than three samples or controls: the replicates are combined.", "Find a taxon", "{count} found",
    "Click a sector to zoom in; click the centre to go one level up.", "about equal", "mean of {count}",
    "of all", "of {name}", "Summary", "Taxon", "Share in samples",
    "Share in control", "Difference, pp", "Ratio", "Spread, pp", "Show", "All taxa", "Differences only",
    "Find in the table", "Click a row to show the taxon in the chart.", "Rows {first}–{last} of {total}",
    "Previous page", "Next page", "Samples", "Controls", "Sample", "Control", "more in {label}",
    "only in {label}", "Reads", "Read pairs", "Reads or pairs", "Made by MetaPool {version} on {date}.",
    "Level", "Min. reads", "Colour", "Role", "Objects", "Classified", "Run started", "Database",
    "Taxa at the level: {level}", "How it was compared", "Files: {files}.",
    "The samples were analysed with different databases: {names}.",
    "Where the samples' taxonomies differ ({count} taxa), the chart follows the first sample.",
    "The samples were analysed with different search modes: {modes}.",
    "The samples were analysed with different search settings: {settings}.", *SETTINGS.values(), "yes", "no",
    "Some samples count single reads and others read pairs; each share is of its own sample.",
    "The chart shows up to six samples without a control; mark controls to compare two groups.",
    "The chart could not be made: {reason}",
    COUNTS, COUNTS_TESTED, *METHODS, *NOTES, *FOLD_NOTES, UNCHANGED, NOSCRIPT,
)
README = """MetaPool — sample comparison
============================

report.html
    The report: what was compared and how, the comparative Krona and the table
    (opens in a web browser; no internet needed).
krona.html
    The comparative Krona alone, on the whole window.
comparison_{rank}.tsv, comparison_{rank}.csv
    The table, tab- or comma-separated; its lines starting with # say what was
    compared and how.
comparison.json
    The settings, the compared reports (with the SHA-256 of their summary.json)
    and the SHA-256 of every file here.

Reads and analyses are not changed: finished results are compared. Shares are of
all reads (pairs) of each analysed file: shares of reads, not of cells.
"""


def comparisons_folder(project_root: str | Path) -> Path:
    """The one folder of comparisons, inside the MetaPool folder (like MetaCleaner-results)."""
    return Path(project_root) / FOLDER


def _say(translate: Callable[[str], str], text: str, **values) -> str:
    result = translate(text)
    return result.format(**values) if values else result


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _summary(report: Path) -> dict:
    raw = (report / "summary.json").read_bytes()
    summary = json.loads(raw.decode("utf-8"))
    provenance = summary.get("provenance") or {}
    database, profile = provenance.get("database") or {}, provenance.get("profile") or {}
    asked = MEM_SETTINGS if profile.get("mode") == "mem" else SETTINGS
    return {"summary_sha256": hashlib.sha256(raw).hexdigest(), "objects": int(summary["objects"]),
            "classified": int(summary["classified"]), "object_type": str(summary.get("object_type") or "read"),
            "database": {"db_id": database.get("db_id"), "manifest_sha256": database.get("manifest_sha256"),
                         "taxonomy_sha256": (database.get("taxonomy") or {}).get("sha256")},
            "search_mode": profile.get("mode"),
            "search_settings": {key: profile[key] for key in asked if key in profile}}


def chart_series(result: dict, translate: Callable[[str], str]) -> tuple[dict, str | None]:
    """The chart's samples, groups and fold settings for `result`, and the palette mode
    (compare_tree.series_colours: «each», «groups» or None when there is no chart)."""
    roles, labels = result["roles"], result["labels"]
    colours, mode = series_colours(roles)
    samples = [index for index, role in enumerate(roles) if role == "sample"]
    controls = [index for index, role in enumerate(roles) if role == "control"]
    series = [{"label": label, "role": role, "role_label": translate("Control") if role == "control" else "",
               "color": colour or GROUP_COLOURS[0 if role == "sample" else 1], "objects": objects}
              for label, role, colour, objects in zip(labels, roles, colours, result["objects"])]
    groups = fold = None
    if controls:
        groups = [{"label": translate("Samples"), "color": GROUP_COLOURS[0], "members": samples},
                  {"label": translate("Controls"), "color": GROUP_COLOURS[1], "members": controls}]
        fold = {"first": {"label": labels[samples[0]] if len(samples) == 1 else translate("Samples"),
                          "members": samples, "more": translate("More in the samples"),
                          "only": translate("Only in the samples")},
                "second": {"label": labels[controls[0]] if len(controls) == 1 else translate("Controls"),
                           "members": controls, "more": translate("More in the control"),
                           "only": translate("Only in the control")}}
    elif len(samples) == 2:
        fold = {key: {"label": labels[index], "members": [index],
                      "more": _say(translate, "more in {label}", label=labels[index]),
                      "only": _say(translate, "only in {label}", label=labels[index])}
                for key, index in (("first", samples[0]), ("second", samples[1]))}
    if fold is not None:
        fold["colors"] = fold_colours()
    return {"series": series, "each": mode == "each", "groups": groups, "fold": fold}, mode


def _table_rows(result: dict) -> list[dict]:
    rows = []
    for row in result["rows"]:
        ratio = row["ratio"]
        rows.append({"c": row["category"], "t": row["taxid"], "n": row["name"], "p": row["path"],
                     "s": [round(share, 6) for share in row["shares"]], "r": row["reads"],
                     "ms": round(row["sample_share"], 6),
                     "mc": None if row["control_share"] is None else round(row["control_share"], 6),
                     "d": None if row["difference"] is None else round(row["difference"], 6),
                     "x": None if ratio is None or math.isinf(ratio) else round(ratio, 6),
                     "q": row["q"] if row["q"] is not None and math.isfinite(row["q"]) else None,
                     "sp": round(row["spread"], 6)})
    return rows


def _warnings(summaries: list[dict], conflicts: int, translate: Callable[[str], str]) -> list[str]:
    found = []
    databases = {(item["database"]["db_id"], item["database"]["manifest_sha256"]) for item in summaries}
    if len(databases) > 1:
        names = ", ".join(sorted({str(db_id or "?") for db_id, _ in databases}))
        found.append(_say(translate, "The samples were analysed with different databases: {names}.", names=names))
    if conflicts:
        found.append(_say(translate, "Where the samples' taxonomies differ ({count} taxa), the chart follows the "
                                     "first sample.", count=conflicts))
    modes = {str(item["search_mode"] or "?").upper().replace("GREEDY", "Greedy") for item in summaries}
    if len(modes) > 1:
        found.append(_say(translate, "The samples were analysed with different search modes: {modes}.",
                          modes=", ".join(sorted(modes))))
    differing = []
    for key, name in SETTINGS.items():
        values = {item["search_settings"][key] for item in summaries if key in item["search_settings"]}
        if len(values) > 1:
            said = (translate("yes" if value else "no") if isinstance(value, bool) else f"{value:g}"
                    for value in sorted(values))
            differing.append(f"{translate(name)}: {' / '.join(said)}")
    if differing:
        found.append(_say(translate, "The samples were analysed with different search settings: {settings}.",
                          settings="; ".join(differing)))
    if len({item["object_type"] for item in summaries}) > 1:
        found.append(translate("Some samples count single reads and others read pairs; each share is of its "
                               "own sample."))
    return found


def _unit(summaries: list[dict], translate: Callable[[str], str]) -> str:
    """The heading of the read counts: reads, read pairs, or both when the samples differ."""
    kinds = {item["object_type"] for item in summaries}
    if kinds == {"read"}:
        return translate("Reads")
    if kinds == {"read_pair"}:
        return translate("Read pairs")
    return translate("Reads or pairs")


def _samples_table(result: dict, sources: list[dict], summaries: list[dict], colours: list[str],
                   translate: Callable[[str], str], language: str) -> str:
    esc = html.escape
    head = "".join(f"<th{kind}>{esc(translate(title))}</th>" for title, kind in (
        ("Colour", ""), ("Sample", ""), ("Role", ""), ("Objects", " class='num'"), ("Classified", " class='num'"),
        ("Run started", ""), ("Database", "")))
    body = []
    for label, role, source, summary, colour in zip(result["labels"], result["roles"], sources, summaries, colours):
        share = 100.0 * summary["classified"] / summary["objects"]
        mark = f"<span class='mp-sw' style='background:{colour}'></span>" if colour else ""
        body.append(f"<tr><td>{mark}</td><td>{esc(label)}</td>"
                    f"<td>{esc(translate('Control' if role == 'control' else 'Sample'))}</td>"
                    f"<td class='num'>{number(summary['objects'], 0, language)}</td>"
                    f"<td class='num'>{percent(share, 1, language)}</td>"
                    f"<td>{esc(str(source.get('started') or ''))}</td>"
                    f"<td>{esc(str(summary['database']['db_id'] or ''))}</td></tr>")
    return (f"<div class='mp-scroll'><table class='mp-samples'><thead><tr>{head}</tr></thead>"
            f"<tbody>{''.join(body)}</tbody></table></div>")


def counts_line(result: dict, translate: Callable[[str], str]) -> str:
    """How many taxa fell into each category (the window shows the same line)."""
    counts = result["counts"]
    values = dict(only=counts["only_sample"], enriched=counts["enriched"], similar=counts["similar"],
                  depleted=counts["depleted"], control=counts["only_control"], few=counts["few_reads"])
    if result["tested"]:
        return _say(translate, COUNTS_TESTED, enriched_ns=counts["enriched_ns"], depleted_ns=counts["depleted_ns"],
                    **values)
    return _say(translate, COUNTS, **values)


def _method(result: dict, translate: Callable[[str], str]) -> str:
    if not result["controlled"]:
        return translate(METHODS[2])
    return translate(METHODS[0] if result["tested"] else METHODS[1])


def write_comparison(parent: str | Path, *, result: dict, reports: list[str | Path], sources: list[dict],
                     rank: str, rank_label: str, translate: Callable[[str], str] = lambda text: text,
                     language: str = "en", version: str = "", now: datetime | None = None,
                     check_cancelled: Callable[[], None] | None = None) -> Path:
    """Write the folder of a comparison and return it (its ordinary path).

    result: compare.compare(); reports: the report folder of each compared sample, in the order
    of result["labels"]; sources: for each, what the window knows of it (run_id, sample number,
    «started»), kept in comparison.json."""
    check = check_cancelled or (lambda: None)
    labels = result["labels"]
    if not len(reports) == len(sources) == len(labels):
        raise ValueError("Every compared sample needs its report folder")
    if not rank or any(char in '\\/:*?"<>|' for char in rank):
        raise ValueError("Unknown level")
    reports = [Path(report) for report in reports]
    summaries = [_summary(report) for report in reports]
    for summary, objects in zip(summaries, result["objects"]):
        if summary["objects"] != objects:
            raise ValueError("A report changed during the comparison")
    now = now or datetime.now()
    say = lambda text, **values: _say(translate, text, **values)  # noqa: E731
    shown, mode = chart_series(result, translate)
    colours = [item["color"] if mode is not None else "" for item in shown["series"]]
    texts = {text: translate(text) for text in TEXTS}
    tree, problem, conflicts = None, None, 0
    if mode is None:
        problem = say("The chart shows up to six samples without a control; mark controls to compare two groups.")
    else:
        try:
            joined = join_trees([read_tree(report, label) for report, label in zip(reports, labels)],
                                root_name=translate("All reads"), unclassified_name=translate("Unclassified"))
            tree, conflicts = joined.as_json(), joined.conflicts
        except (OSError, ValueError, KeyError, sqlite3.Error) as error:
            problem = say("The chart could not be made: {reason}", reason=str(error))
    check()
    warnings = _warnings(summaries, conflicts, translate)
    unit = _unit(summaries, translate)
    title = translate("Sample comparison")
    made = say("Made by MetaPool {version} on {date}.", version=version, date=now.strftime("%Y-%m-%d %H:%M"))
    esc = html.escape
    names = [f"comparison_{rank}.tsv", f"comparison_{rank}.csv", "comparison.json", "README.txt"]
    names = ["report.html"] + (["krona.html"] if tree is not None else []) + names
    data = dict(shown, texts=texts, unit=unit, tree=tree, percent=percent_sign(language))
    note = lambda text: f"<div class='note'><p>{esc(text)}</p></div>"  # noqa: E731
    warning_html = "".join(note(text) for text in warnings)
    noscript = f"<noscript>{note(translate(NOSCRIPT))}</noscript>"
    settings = (f"{esc(translate('Level'))}: {esc(rank_label)}. {esc(translate('Fold difference'))}: "
                f"{esc(number(result['fold'], 1, language))}; {esc(translate('Min. reads'))}: {result['min_reads']}.")
    summary_line = counts_line(result, translate) + " " if result["controlled"] else ""
    notes = [translate(note) for note in NOTES + (FOLD_NOTES if shown["fold"] is not None else ())]
    notes.append(translate(UNCHANGED))
    chart_html = ("<div id='mp-chart' class='mp-chart'></div>" if tree is not None
                  else note(problem or ""))
    section = lambda heading, *inside: f"<section><h2>{esc(heading)}</h2>{''.join(inside)}</section>"  # noqa: E731
    report_content = "".join((
        f"<main><h1>{esc(title)}</h1><p class='sub'>{esc(made)} {settings}</p>{noscript}{warning_html}",
        section(translate("Samples"), _samples_table(result, sources, summaries, colours, translate, language)),
        section(translate("Comparative Krona"), chart_html),
        section(say("Taxa at the level: {level}", level=rank_label),
                f"<p>{esc(summary_line + _method(result, translate))}</p><div id='mp-table'></div>"),
        section(translate("How it was compared"), "<ul>", *(f"<li>{esc(text)}</li>" for text in notes), "</ul>",
                f"<p class='mp-note'>{esc(say('Files: {files}.', files=', '.join(names)))}</p>"),
        "</main>"))
    table = {"rows": _table_rows(result), "labels": labels, "controlled": result["controlled"],
             "tested": result["tested"], "categories": {key: translate(CATEGORY_LABELS[key]) for key in CATEGORIES}}
    parent = Path(parent)
    parent.mkdir(parents=True, exist_ok=True)
    stem = f"{now:%Y-%m-%d_%H-%M-%S}_{rank}"
    staging = parent / f".{stem}.partial-{secrets.token_hex(6)}"
    staging.mkdir()
    try:
        (staging / "report.html").write_text(page(language=language, title=title, body_class="mp-page",
                                                  content=report_content, data=dict(data, table=table)),
                                             encoding="utf-8", newline="\n")
        if tree is not None:
            whole = (f"<div class='mp-whole'><h1>{esc(title)}</h1><p class='sub'>{esc(', '.join(labels))}. "
                     f"{esc(made)}</p>{noscript}{warning_html}<div id='mp-chart' data-fill='window'></div></div>")
            (staging / "krona.html").write_text(page(language=language, title=title, body_class="mp-page",
                                                     content=whole, data=data), encoding="utf-8", newline="\n")
        write_table(result, staging / f"comparison_{rank}.tsv")
        write_table(result, staging / f"comparison_{rank}.csv")
        (staging / "README.txt").write_text(README.format(rank=rank), encoding="utf-8", newline="\r\n")
        check()
        record = {
            "schema_version": 1, "kind": "metapool_sample_comparison",
            "created": now.astimezone().isoformat(timespec="seconds"), "metapool_version": version,
            "language": language, "level": rank, "test": method_description(result),
            "settings": {"fold": result["fold"], "min_reads": result["min_reads"], "alpha": result["alpha"]},
            "controlled": result["controlled"], "tested": result["tested"],
            "counts": result["counts"] if result["controlled"] else None,
            "samples": [dict(source, label=label, role=role, colour=colour, report=str(public_path(report)), **summary)
                        for source, label, role, colour, report, summary
                        in zip(sources, labels, result["roles"], colours, reports, summaries)],
            "chart": {"made": tree is not None, "problem": problem, "colours": mode,
                      "nodes": len(tree["taxid"]) if tree else 0, "taxonomy_conflicts": conflicts},
            "warnings": warnings,
            "files": {name: {"sha256": _sha256(staging / name), "size_bytes": (staging / name).stat().st_size}
                      for name in names if name != "comparison.json"},
        }
        (staging / "comparison.json").write_text(json.dumps(record, indent=2, ensure_ascii=False, allow_nan=False)
                                                 + "\n", encoding="utf-8", newline="\n")
        for attempt in range(1, 100):
            final = parent / (stem if attempt == 1 else f"{stem}_{attempt}")
            if final.exists():
                continue
            try:
                with_lock_retry(lambda: rename_new(staging, final), check_cancelled=check)
            except FileExistsError:
                continue
            return Path(public_path(final))
        raise FileExistsError("Too many comparisons with this name")
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
