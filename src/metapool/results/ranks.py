"""Taxon names, lineages and per-rank summaries for a finished report.

Semantics follow Kaiju 1.10.3 helper programs (vendor/kaiju-1.10.3/src):

* ``kaiju-addTaxonNames -p``: the path walks from the taxon up to, but
  excluding, the root; each name is followed by ``"; "``. A taxid without a
  scientific name is written as ``taxonid:<id>`` (util.cpp getTaxonNameFromId).
* ``kaiju2table -r <rank>``: counts of non-viral taxa are added to every
  ancestor below the root; a viral taxon (descendant of 10239, or 10239 itself)
  keeps its own count and is reported as one "Viruses" row unless viruses are
  expanded. Objects classified above the rank form the "cannot be assigned"
  row: total - unclassified - rank sum - viral objects. They are counted here
  one by one (1.0): in a taxonomy of the user's own a taxon may lie under
  another of its rank, and an object counted for both would be taken off twice.

These tables only describe the final, already verified classification. They
never change a status, taxid or score. The full nodes.dmp is staged in a
throwaway SQLite file so a large taxonomy does not have to live in RAM; only
observed lineages enter the published report.
"""

import sqlite3
from pathlib import Path
from typing import Callable

from metapool.kaiju_pins import VERSION as KAIJU_VERSION

SUMMARY_RANKS = ("phylum", "class", "order", "family", "genus", "species")
PATH_RANKS = ("superkingdom",) + SUMMARY_RANKS
# NCBI renamed the top cellular rank in 2025; both spellings fill one column.
RANK_ALIASES = {"domain": "superkingdom"}
VIRUSES = 10239


class TaxonomyTableError(ValueError):
    pass


def unnamed(taxid: int) -> str:
    return f"taxonid:{taxid}"


def _stage_nodes(nodes: Path, scratch: Path, check: Callable[[], None]) -> sqlite3.Connection:
    staged = sqlite3.connect(scratch)
    staged.execute("PRAGMA journal_mode=OFF")
    staged.execute("PRAGMA synchronous=OFF")
    staged.execute("CREATE TABLE nodes(taxid INTEGER PRIMARY KEY, parent INTEGER NOT NULL, rank TEXT NOT NULL)")
    batch = []
    try:
        with Path(nodes).open(encoding="utf-8") as stream:
            for number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                fields = line.split("|")
                try:
                    batch.append((int(fields[0].strip()), int(fields[1].strip()), fields[2].strip()))
                    if not "0" <= line[0] <= "9":
                        raise ValueError("Kaiju passes over a row whose number does not stand at its beginning")
                except (ValueError, IndexError) as error:
                    raise TaxonomyTableError(f"Malformed nodes.dmp line {number}") from error
                if len(batch) == 10000:
                    check()
                    staged.executemany("INSERT INTO nodes VALUES (?,?,?)", batch)
                    batch.clear()
        staged.executemany("INSERT INTO nodes VALUES (?,?,?)", batch)
    except sqlite3.IntegrityError as error:
        staged.close()
        raise TaxonomyTableError("Duplicate taxonomy node in nodes.dmp") from error
    except BaseException:
        staged.close()  # an open file cannot be removed with its staging folder on Windows
        raise
    staged.commit()
    return staged


def _scientific_names(names: Path | None, wanted: set[int], check: Callable[[], None]) -> dict[int, str]:
    found: dict[int, str] = {}
    if names is None:
        return found
    with Path(names).open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            if number % 10000 == 0:
                check()
            fields = [field.strip() for field in line.split("|")]
            if len(fields) < 4 or fields[3] != "scientific name":
                continue
            try:
                taxid = int(fields[0])
            except ValueError as error:
                raise TaxonomyTableError(f"Invalid name taxid at line {number}") from error
            # Kaiju keeps the first scientific name (unordered_map::emplace).
            if taxid in wanted and taxid not in found:
                found[taxid] = fields[1]
    return found


def add_taxonomy_tables(connection: sqlite3.Connection, *, nodes: Path, names: Path | None,
                        scratch: Path, total: int, unclassified: int,
                        check: Callable[[], None], taxonomy: sqlite3.Connection | None = None) -> dict:
    """Create lineage, taxa_detail and rank_summary from the objects table.

    taxonomy: an indexed copy of exactly these nodes/names (taxonomy_cache);
    without it the full dumps are parsed here.
    """
    staged = taxonomy if taxonomy is not None else _stage_nodes(nodes, scratch, check)
    try:
        parents: dict[int, int] = {}
        ranks: dict[int, str] = {}
        observed = [row[0] for row in connection.execute(
            "SELECT DISTINCT taxid FROM objects WHERE status='C' ORDER BY taxid")]
        for taxid in observed:
            check()
            node, seen = taxid, set()
            while node not in parents:
                if node in seen:
                    raise TaxonomyTableError(f"Taxonomy cycle at {node}")
                seen.add(node)
                row = staged.execute("SELECT parent, rank FROM nodes WHERE taxid=?", (node,)).fetchone()
                if row is None:
                    raise TaxonomyTableError(f"Taxid {node} absent from the pinned nodes.dmp")
                parents[node], ranks[node] = row
                if row[0] == node:
                    break
                node = row[0]
            else:  # it met a node known by now: one of this very walk is a cycle, which would never end below
                if node in seen and parents[node] != node:
                    raise TaxonomyTableError(f"Taxonomy cycle at {node}")
    finally:
        if taxonomy is None:
            staged.close()
            Path(scratch).unlink(missing_ok=True)

    if taxonomy is not None:
        found = {}
        for taxid in parents:
            row = taxonomy.execute("SELECT first FROM names WHERE taxid=?", (taxid,)).fetchone()
            if row is not None:
                found[taxid] = row[0]
    else:
        found = _scientific_names(names, set(parents), check)
    name = {taxid: found.get(taxid, unnamed(taxid)) for taxid in parents}
    paths: dict[int, str] = {}
    viral: dict[int, bool] = {}
    for taxid in parents:
        chain, node = [], taxid
        while node not in paths:
            chain.append(node)
            if parents[node] == node:
                paths[node], viral[node] = "", node == VIRUSES
                chain.pop()
                break
            node = parents[node]
        for node in reversed(chain):
            parent = parents[node]
            paths[node] = paths[parent] + name[node] + "; "
            viral[node] = node == VIRUSES or viral[parent]

    connection.execute("CREATE TABLE lineage(taxid INTEGER PRIMARY KEY, parent INTEGER NOT NULL, "
                       "rank TEXT NOT NULL, name TEXT NOT NULL, path TEXT NOT NULL, viral INTEGER NOT NULL)")
    connection.executemany("INSERT INTO lineage VALUES (?,?,?,?,?,?)",
                           ((taxid, parents[taxid], ranks[taxid], name[taxid], paths[taxid], int(viral[taxid]))
                            for taxid in parents))

    counts = dict(connection.execute("SELECT taxid, count(*) FROM objects WHERE status='C' GROUP BY taxid"))
    if sum(counts.values()) != total - unclassified:
        raise TaxonomyTableError("The taxa's counts do not add up to the classified objects")
    columns = ", ".join(f'"{rank}" TEXT' for rank in PATH_RANKS)
    connection.execute(f"CREATE TABLE taxa_detail(taxid INTEGER PRIMARY KEY, objects INTEGER NOT NULL, "
                       f"rank TEXT NOT NULL, name TEXT NOT NULL, path TEXT NOT NULL, viral INTEGER NOT NULL, {columns})")
    above = dict.fromkeys(SUMMARY_RANKS, 0)
    for taxid in observed:
        at_rank = dict.fromkeys(PATH_RANKS)
        node = taxid
        while parents[node] != node:
            rank = RANK_ALIASES.get(ranks[node], ranks[node])
            if rank in at_rank and at_rank[rank] is None:
                at_rank[rank] = name[node]
            node = parents[node]
        connection.execute(f"INSERT INTO taxa_detail VALUES (?,?,?,?,?,?,{','.join('?' * len(PATH_RANKS))})",
                           (taxid, counts[taxid], ranks[taxid], name[taxid], paths[taxid], int(viral[taxid]),
                            *(at_rank[rank] for rank in PATH_RANKS)))
        for rank in SUMMARY_RANKS:
            if at_rank[rank] is None and not viral[taxid]:
                above[rank] += counts[taxid]

    summarized: dict[int, int] = {}
    virus_objects = 0
    for taxid, count in counts.items():
        if viral[taxid]:
            summarized[taxid] = summarized.get(taxid, 0) + count
            virus_objects += count
            continue
        node = taxid
        while parents[node] != node:
            summarized[node] = summarized.get(node, 0) + count
            node = parents[node]

    connection.execute("CREATE TABLE rank_summary(rank TEXT NOT NULL, kind TEXT NOT NULL, "
                       "taxid INTEGER, objects INTEGER NOT NULL)")
    # Expanded viruses (kaiju2table -e): own counts, identical for every rank.
    connection.executemany("INSERT INTO rank_summary VALUES ('*','virus',?,?)",
                           ((taxid, count) for taxid, count in sorted(summarized.items()) if viral[taxid]))
    for rank in SUMMARY_RANKS:
        rows = [(taxid, count) for taxid, count in summarized.items()
                if not viral[taxid] and ranks[taxid] == rank]
        connection.executemany("INSERT INTO rank_summary VALUES (?, 'taxon', ?, ?)",
                               ((rank, taxid, count) for taxid, count in rows))
        connection.executemany("INSERT INTO rank_summary VALUES (?,?,?,?)",
                               [(rank, "viruses", VIRUSES, virus_objects), (rank, "above", None, above[rank]),
                                (rank, "unclassified", None, unclassified)])
    connection.execute("CREATE INDEX rank_summary_rank ON rank_summary(rank, kind)")
    return {"schema_version": 1, "summary_ranks": list(SUMMARY_RANKS), "path_ranks": list(PATH_RANKS),
            "lineage_taxa": len(parents), "viral_objects": virus_objects,
            "semantics": f"kaiju-addTaxonNames -p / kaiju2table {KAIJU_VERSION}"}


SORT_COLUMNS = {"objects": "objects", "name": "name COLLATE NOCASE", "taxid": "taxid", "rank": "rank"}


def query_taxa(db: sqlite3.Connection, *, rank: str = "final", search: str = "", sort: str = "objects",
               descending: bool = True, offset: int = 0, limit: int = 100,
               expand_viruses: bool = False) -> tuple[list[dict], int]:
    """Bounded, searchable, sortable page. ``rank='final'`` lists assigned taxids."""
    if sort not in SORT_COLUMNS or offset < 0 or not 1 <= limit <= 1000:
        raise ValueError("Invalid taxa query")
    if rank == "final":
        source = "SELECT taxid, objects, rank, name, path FROM taxa_detail"
    elif rank in SUMMARY_RANKS:
        virus_rows = (" UNION ALL SELECT s.taxid, s.objects, l.rank, l.name, l.path FROM rank_summary s "
                      "JOIN lineage l USING(taxid) WHERE s.rank='*' AND s.kind='virus'") if expand_viruses else ""
        source = ("SELECT s.taxid, s.objects, l.rank, l.name, l.path FROM rank_summary s JOIN lineage l USING(taxid) "
                  f"WHERE s.rank=? AND s.kind='taxon'{virus_rows}")
    else:
        raise ValueError("Unknown rank")
    arguments: list = [rank] if rank != "final" else []
    where = ""
    text = search.strip()
    if text:
        if text.isascii() and text.isdigit() and len(text) <= 18:  # «²» is a digit too, and SQLite holds 64 bits
            where, extra = " WHERE taxid=? OR name LIKE ? ESCAPE '\\'", [int(text)]
        else:
            where, extra = " WHERE name LIKE ? ESCAPE '\\' OR path LIKE ? ESCAPE '\\'", []
        pattern = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        extra += [pattern] * (2 - len(extra))
        arguments += extra
    query = f"SELECT * FROM ({source}){where}"
    total = db.execute(f"SELECT count(*) FROM ({query})", arguments).fetchone()[0]
    order = f"{SORT_COLUMNS[sort]} {'DESC' if descending else 'ASC'}, taxid"
    rows = db.execute(f"{query} ORDER BY {order} LIMIT ? OFFSET ?", arguments + [limit, offset])
    return [{"taxid": taxid, "objects": objects, "rank": node_rank, "name": node_name, "path": path}
            for taxid, objects, node_rank, node_name, path in rows], total


def rank_totals(db: sqlite3.Connection, rank: str) -> dict:
    """The kaiju2table footer rows (viruses, above rank, unclassified) for a rank."""
    if rank not in SUMMARY_RANKS:
        raise ValueError("Unknown rank")
    return {kind: objects for kind, objects in db.execute(
        "SELECT kind, objects FROM rank_summary WHERE rank=? AND kind!='taxon'", (rank,))}
