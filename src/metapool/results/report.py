"""Disk-backed report and exports, with read pairs counted as one object."""

import csv
import html
import json
from pathlib import Path
import sqlite3
from typing import Callable
from urllib.parse import quote

from metapool.engines.kaiju.output import parse_results
from metapool.results import look
from metapool.results.ranks import (PATH_RANKS, SUMMARY_RANKS, TaxonomyTableError, add_taxonomy_tables,
                                    query_taxa, rank_totals)
from metapool.engines.kaiju.registry import sha256_file
from metapool.core.files import staging_directory, publish_directory
from metapool.core.winpaths import io_path


class ReportError(ValueError):
    pass


def build_report(result: str | Path, metadata: str | Path, destination: str | Path,
                 *, profile_mode: str, paired: bool, names: str | Path | None = None,
                 nodes: str | Path | None = None,
                 provenance: dict | None = None, experimental: bool = False,
                 execution_mode: str | None = None,
                 taxonomy_cache: str | Path | None = None,
                 check_cancelled: Callable[[], None] | None = None) -> Path:
    """Require complete ordinal mapping before publishing a report directory.

    SQLite limits RAM for objects and taxon counts. Original names are values,
    never keys: repeated FASTQ identifiers remain distinct observations.
    taxonomy_cache: a folder for the indexed nodes/names pair (taxonomy_cache),
    shared by later reports; without it the full dumps are parsed here.
    """
    if profile_mode not in {"mem", "greedy"}:
        raise ReportError("Unknown score/length semantics")
    execution_mode = execution_mode or ("experimental_parts" if experimental else "monolithic")
    if execution_mode not in {"monolithic", "experimental_parts", "mem_replay", "greedy_replay"}:
        raise ReportError("Unknown execution mode")
    if execution_mode == "mem_replay" and profile_mode != "mem":
        raise ReportError("MEM replay reports require the MEM profile")
    if execution_mode == "greedy_replay" and profile_mode != "greedy":
        raise ReportError("Greedy replay reports require the Greedy profile")
    pinned = [(Path(result), sha256_file(result)), (Path(metadata), sha256_file(metadata))]
    if names is not None:
        pinned.append((Path(names), sha256_file(names)))
    if nodes is not None:
        pinned.append((Path(nodes), sha256_file(nodes)))
    destination = Path(destination).resolve()
    if destination.exists():
        raise FileExistsError("A report already exists; refusing replacement")
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = staging_directory(destination.parent, f".{destination.name}.report-")
    connection = sqlite3.connect(staging / "results.sqlite")
    check = check_cancelled or (lambda: None)
    taxonomy = None
    try:
        connection.execute("PRAGMA cache_size=-8192")
        connection.execute("PRAGMA temp_store=FILE")
        connection.execute("CREATE TABLE objects(id TEXT PRIMARY KEY, ordinal INTEGER UNIQUE NOT NULL, "
                           "header1 TEXT NOT NULL, header2 TEXT, status TEXT, taxid INTEGER, metric INTEGER)")
        total = 0

        def inputs():
            nonlocal total
            with Path(metadata).open(encoding="utf-8") as stream:
                for total, line in enumerate(stream, 1):
                    check()
                    row = json.loads(line)
                    if row["ordinal"] != total or not row["id"] or not isinstance(row["header1"], str):
                        raise ReportError("Input metadata must have contiguous unique ordinals")
                    if paired != (row.get("header2") is not None):
                        raise ReportError("Input metadata does not match paired/single mode")
                    yield row["id"], row["ordinal"], row["header1"], row.get("header2")
        try:
            connection.executemany("INSERT INTO objects(id,ordinal,header1,header2) VALUES (?,?,?,?)", inputs())
        except sqlite3.IntegrityError as error:
            raise ReportError("Duplicate input metadata ID/ordinal") from error
        if total == 0:
            raise ReportError("Empty input cannot be published as an analysis")
        for row in parse_results(result):
            check()
            changed = connection.execute("UPDATE objects SET status=?,taxid=?,metric=? WHERE id=? AND status IS NULL",
                                         (row.status, row.taxid, row.metric if row.status == "C" else None, row.object_id)).rowcount
            if changed != 1:
                raise ReportError(f"Unknown or duplicate result ID {row.object_id}")
        if connection.execute("SELECT count(*) FROM objects WHERE status IS NULL").fetchone()[0]:
            raise ReportError("Incomplete results; report is not final")
        connection.execute("CREATE INDEX objects_taxid ON objects(taxid)")
        connection.execute("CREATE TABLE taxa(taxid INTEGER PRIMARY KEY, count INTEGER NOT NULL, name TEXT NOT NULL)")
        connection.execute("INSERT INTO taxa SELECT taxid,count(*),CAST(taxid AS TEXT) FROM objects WHERE status='C' GROUP BY taxid")
        if names is not None and nodes is not None and taxonomy_cache is not None:
            from metapool.results.taxonomy_cache import TaxonomyCacheError, cached_taxonomy
            try:
                indexed = cached_taxonomy(nodes, names, taxonomy_cache, check)
            except TaxonomyCacheError as error:
                raise ReportError(str(error)) from error
            taxonomy = sqlite3.connect(f"{indexed.resolve().as_uri()}?mode=ro", uri=True)
            for (taxid,) in connection.execute("SELECT taxid FROM taxa").fetchall():
                check()
                row = taxonomy.execute("SELECT first FROM names WHERE taxid=?", (taxid,)).fetchone()
                if row is not None:
                    connection.execute("UPDATE taxa SET name=? WHERE taxid=?", (row[0], taxid))
        elif names is not None:
            unnamed = {taxid for (taxid,) in connection.execute("SELECT taxid FROM taxa")}
            with Path(names).open(encoding="utf-8") as stream:
                for number, line in enumerate(stream, 1):
                    check()
                    fields = [field.strip() for field in line.split("|")]
                    if len(fields) < 4:
                        raise ReportError(f"Malformed names.dmp line {number}")
                    if fields[3] == "scientific name":
                        try:
                            taxid = int(fields[0])
                        except ValueError as error:
                            raise ReportError(f"Invalid name taxid at line {number}") from error
                        if taxid in unnamed:        # the first name counts, as for Kaiju's programs
                            unnamed.discard(taxid)
                            connection.execute("UPDATE taxa SET name=? WHERE taxid=?", (fields[1], taxid))
        classified = connection.execute("SELECT count(*) FROM objects WHERE status='C'").fetchone()[0]
        taxonomy_tables = None
        if nodes is not None:
            try:
                taxonomy_tables = add_taxonomy_tables(connection, nodes=Path(nodes), names=names,
                                                      scratch=staging / ".nodes-staging.sqlite", total=total,
                                                      unclassified=total - classified, check=check,
                                                      taxonomy=taxonomy)
            except TaxonomyTableError as error:
                raise ReportError(str(error)) from error
        summary = {"schema_version": 1, "objects": total, "classified": classified,
                   "unclassified": total - classified, "object_type": "read_pair" if paired else "read",
                   "metric_type": "match_length_aa" if profile_mode == "mem" else "greedy_score",
                   "percent_classified_all_objects": classified * 100.0 / total,
                   "taxa_count": connection.execute("SELECT count(*) FROM taxa").fetchone()[0],
                   "result_sha256": pinned[0][1], "metadata_sha256": pinned[1][1],
                   "experimental_partitioned": experimental, "provenance": provenance or {},
                   "execution_mode": execution_mode,
                   "abundance_definition": "read/read-pair counts; not cell abundance",
                   "taxon_assignment": "final taxid only; no ancestor double counting"}
        if taxonomy_tables is not None:
            summary["taxonomy_tables"] = taxonomy_tables
        connection.commit()
        (staging / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        with (staging / "taxa.tsv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, delimiter="\t")
            writer.writerow(["taxid", "scientific_name", "objects", "percent_all_objects", "percent_classified_objects"])
            for taxid, count, name in connection.execute("SELECT taxid,count,name FROM taxa ORDER BY count DESC,taxid"):
                check()
                writer.writerow([taxid, name, count, f"{count * 100.0 / total:.8f}", f"{count * 100.0 / classified:.8f}"])
        header = ["ordinal", "object_id", "input_header_r1", "input_header_r2", "status", "taxid", summary["metric_type"]]
        select = ("SELECT o.ordinal,o.id,o.header1,o.header2,o.status,o.taxid,o.metric FROM objects o "
                  "ORDER BY o.ordinal")
        if taxonomy_tables is not None:
            # kaiju-addTaxonNames columns; unclassified objects keep them empty.
            header += ["taxon_name", "taxon_rank", "taxon_path"]
            select = ("SELECT o.ordinal,o.id,o.header1,o.header2,o.status,o.taxid,o.metric,l.name,l.rank,l.path "
                      "FROM objects o LEFT JOIN lineage l ON o.status='C' AND l.taxid=o.taxid ORDER BY o.ordinal")
        # both files in one pass over the reads, a block of rows at a time
        with (staging / "objects.tsv").open("w", encoding="utf-8", newline="") as tabs, \
                (staging / "objects.csv").open("w", encoding="utf-8", newline="") as commas:
            writers = csv.writer(tabs, delimiter="\t"), csv.writer(commas, delimiter=",")
            for writer in writers:
                writer.writerow(header)
            rows = connection.execute(select)
            while block := rows.fetchmany(1024):
                check()
                for writer in writers:
                    writer.writerows(block)
        if taxonomy_tables is not None:
            _write_rank_tables(connection, staging, total, check)
        _html_report(connection, staging, summary)
        connection.close()
        connection = None
        check()
        for path, expected in pinned:
            if sha256_file(path) != expected:
                raise ReportError(f"Report source changed during processing: {path.name}")
        # Ready publication is one directory rename; incomplete reports stay hidden.
        publish_directory(staging, destination, check_cancelled=check)
        return destination
    except Exception as error:
        (staging / "report_failure.json").write_text(json.dumps({"complete": False, "error": str(error)}, ensure_ascii=False), encoding="utf-8")
        raise
    finally:
        if connection is not None:
            connection.close()
        if taxonomy is not None:
            taxonomy.close()


SHOWN_TAXA = 200
STYLE = look.AS_BROWSER + look.BASE + """.wide{overflow-x:auto}
.wide table{width:100%}
td.n,th.n{text-align:right;white-space:nowrap}
td.share{width:112px;padding-right:0}
td.share i{display:block;height:9px;margin-top:6px;background:var(--bar)}
td.path{font-size:13px;color:var(--ink2)}
dl{display:grid;grid-template-columns:max-content 1fr;gap:4px 18px;margin:0}
dt{color:var(--ink2)}
dd{margin:0}
"""
HOW_FAR = {     # what is known of the answers of a mode
    "mem_replay": "MEM over all parts: every selected database part was searched and the answers were merged on disk. In "
                  "MetaPool's checks this mode gives the same answers as single-database Kaiju, including nr_euk 2023 in 47 "
                  "parts (1.59 million reads); this does not prove equivalence for every database.",
    "greedy_replay": "Greedy: every search query went to all selected database parts. In MetaPool's checks this mode gives the "
                     "same answers as single-database Kaiju on small data and a medium database; on a large real database it "
                     "has not been compared yet.",
    "experimental": "Experimental partitioned analysis. Agreement with single-database Kaiju is not certified; differences in "
                    "MEM and Greedy are known."}


def _html_report(connection: sqlite3.Connection, root: Path, summary: dict):
    """report.html: the counts and the first taxa for a browser; everything else lies in the files beside it."""
    def known(group: str, name: str) -> str:
        found = summary["provenance"].get(group)
        return str(found.get(name) or "") if isinstance(found, dict) else ""

    total, unit = summary["objects"], "Read pairs" if summary["object_type"] == "read_pair" else "Reads"
    label, database, version = known("batch_sample", "label"), known("database", "db_id"), known("engine", "version")
    said = ["MEM" if summary["metric_type"] == "match_length_aa" else "Greedy", *([f"database {database}"] if database else []),
            *([f"Kaiju {version}"] if version else [])]
    facts = [(f"{total:,}", unit), (f"{summary['classified']:,}", "Classified"), (f"{summary['unclassified']:,}", "Unclassified"),
             (f"{summary['percent_classified_all_objects']:.1f}%", "Share classified"), (f"{summary['taxa_count']:,}", "Taxa")]
    note = HOW_FAR.get(summary["execution_mode"]) or (HOW_FAR["experimental"] if summary["experimental_partitioned"] else "")
    detailed = "taxonomy_tables" in summary
    query = (f"SELECT taxid,objects,name,rank,path FROM taxa_detail ORDER BY objects DESC,taxid LIMIT {SHOWN_TAXA}" if detailed
             else f"SELECT taxid,count,name,'','' FROM taxa ORDER BY count DESC,taxid LIMIT {SHOWN_TAXA}")
    rows, most = [], None
    for taxid, count, name, rank, path in connection.execute(query):
        most = most or count
        lineage = (f"<td>{html.escape(rank)}</td>", f"<td class='path'>{html.escape(path)}</td>") if detailed else ("", "")
        rows.append(f"<tr><td class='share'><i style='width:{max(1, round(100 * count / most))}%'></i></td><td>{html.escape(name)}</td>"
                    f"<td class='n'>{100.0 * count / total:.3f}%</td><td class='n'>{count:,}</td>{lineage[0]}<td class='n'>{taxid}</td>{lineage[1]}</tr>")
    head = ("<th></th><th>Scientific name</th><th class='n'>Share of all</th>" + f"<th class='n'>{unit}</th>" + ("<th>Rank</th>" if detailed else "")
            + "<th class='n'>Taxid</th>" + ("<th>Lineage</th>" if detailed else ""))
    shown = f" Here are the first {SHOWN_TAXA} of {summary['taxa_count']:,}." if summary["taxa_count"] > SHOWN_TAXA else ""
    link = lambda path, text: f'<a href="{path}">{text}</a>'  # noqa: E731
    files = [("All taxa", link("taxa.tsv", "taxa.tsv") + (", with lineage: " + link("taxa_detail.tsv", "taxa_detail.tsv") if detailed else ""))]
    if detailed:
        files.append(("Counts by rank", ", ".join(link(f"ranks/{rank}.tsv", rank) for rank in SUMMARY_RANKS)))
    files += [(f"Every {unit[:-1].lower()}", link("objects.tsv", "objects.tsv") + " or " + link("objects.csv", "objects.csv")
               + "; an unclassified one has no score"),
              ("Settings and origin", link("summary.json", "summary.json"))]
    content = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(label or "All reads")} — MetaPool</title>
<style>{STYLE}</style>
</head>
<body>
<main>
<h1>{html.escape(label or "All reads")}</h1>
<p class="sub">MetaPool result: {html.escape(", ".join(said))}</p>
<div class="numbers">{"".join(f"<div><b>{value}</b>{title}</div>" for value, title in facts)}</div>
{f'<div class="note"><p>{note}</p></div>' if note else ""}
<section>
<h2>Taxa</h2>
<p>Shares are of all {unit.lower()} of the input: shares of reads, not of cells. Each is counted once, at its final taxid.{shown}</p>
<div class="wide"><table><thead><tr>{head}</tr></thead><tbody>
{chr(10).join(rows)}
</tbody></table></div>
</section>
<section>
<h2>Files</h2>
<dl>{"".join(f"<dt>{title}</dt><dd>{text}</dd>" for title, text in files)}</dl>
</section>
</main>
</body>
</html>
"""
    (root / "report.html").write_text(content, encoding="utf-8")


def _write_rank_tables(connection: sqlite3.Connection, root: Path, total: int, check: Callable[[], None]):
    with (root / "taxa_detail.tsv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, delimiter="\t")
        writer.writerow(["taxid", "scientific_name", "rank", "objects", "percent_all_objects",
                         *PATH_RANKS, "taxon_path"])
        ranked = ",".join(f'"{rank}"' for rank in PATH_RANKS)
        for row in connection.execute(f"SELECT taxid,name,rank,objects,{ranked},path FROM taxa_detail "
                                      "ORDER BY objects DESC, taxid"):
            check()
            taxid, name, rank, objects, *named, path = row
            writer.writerow([taxid, name, rank, objects, f"{objects * 100.0 / total:.8f}",
                             *(value or "NA" for value in named), path])
    (root / "ranks").mkdir()
    for rank in SUMMARY_RANKS:
        with (root / "ranks" / f"{rank}.tsv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, delimiter="\t")
            writer.writerow(["taxid", "scientific_name", "objects", "percent_all_objects", "taxon_path"])
            for taxid, objects, name, path in connection.execute(
                    "SELECT s.taxid, s.objects, l.name, l.path FROM rank_summary s JOIN lineage l USING(taxid) "
                    "WHERE s.rank=? AND s.kind='taxon' ORDER BY s.objects DESC, s.taxid", (rank,)):
                check()
                writer.writerow([taxid, name, objects, f"{objects * 100.0 / total:.8f}", path])
            labels = {"viruses": "Viruses", "above": f"cannot be assigned to a (non-viral) {rank}",
                      "unclassified": "unclassified"}
            footer = dict(connection.execute("SELECT kind, objects FROM rank_summary WHERE rank=? AND kind!='taxon'",
                                             (rank,)))
            for kind, label in labels.items():
                writer.writerow(["10239" if kind == "viruses" else "NA", label, footer[kind],
                                 f"{footer[kind] * 100.0 / total:.8f}", ""])


def _open_report(report: str | Path) -> sqlite3.Connection:
    database = io_path(Path(report) / "results.sqlite").resolve()
    # Encode the filename itself: Path.as_uri treats the extended Windows
    # prefix as a URI authority, which SQLite rejects. Keep mode=ro so a
    # missing report cannot silently become a new empty database.
    return sqlite3.connect("file:" + quote(str(database), safe="") + "?mode=ro", uri=True)


def report_has_ranks(report: str | Path) -> bool:
    db = _open_report(report)
    try:
        return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rank_summary'").fetchone() is not None
    finally:
        db.close()


def search_taxa(report: str | Path, **query) -> tuple[list[dict], int]:
    """Searchable/sortable bounded page; older reports offer only final taxa."""
    db = _open_report(report)
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='taxa_detail'").fetchone():
            return query_taxa(db, **query)
        if query.get("rank", "final") != "final":
            raise ValueError("This report has no rank summaries")
        # A report without nodes.dmp: same interface over the taxa table.
        legacy = sqlite3.connect(":memory:")
        try:
            legacy.execute("CREATE TABLE taxa_detail(taxid INTEGER, objects INTEGER, rank TEXT, name TEXT, path TEXT)")
            legacy.executemany("INSERT INTO taxa_detail VALUES (?,?,'',?,'')",
                               db.execute("SELECT taxid, count, name FROM taxa"))
            return query_taxa(legacy, **query)
        finally:
            legacy.close()
    finally:
        db.close()


def rank_footer(report: str | Path, rank: str) -> dict:
    db = _open_report(report)
    try:
        return rank_totals(db, rank)
    finally:
        db.close()


def read_taxa_page(report: str | Path, offset: int = 0, limit: int = 100) -> list[dict]:
    """Bounded GUI query; never materialize the entire read or taxonomy table."""
    if offset < 0 or not 1 <= limit <= 1000:
        raise ValueError("Invalid report page bounds")
    db = _open_report(report)
    try:
        return [{"taxid": taxid, "name": name, "objects": count}
                for taxid, count, name in db.execute("SELECT taxid,count,name FROM taxa ORDER BY count DESC,taxid LIMIT ? OFFSET ?", (limit, offset))]
    finally:
        db.close()
