"""Broad organism groups of a finished report: bacteria, archaea, fungi, other
eukaryotes and viruses (NCBI taxonomy identifiers).

Each classified object is counted once, in the group whose taxon lies on the
lineage of its final taxid; fungi are checked before the rest of the
eukaryotes. Objects assigned to a taxon above these groups (for example
"cellular organisms" or the root) or to a taxonomy without these identifiers
are "not in a group". Computed from the lineage stored in results.sqlite, so
it works for any report made with nodes.dmp without a new run.
"""

from __future__ import annotations

import sqlite3

# Order matters: the first group found on the lineage wins (fungi before eukaryotes).
GROUPS = (("bacteria", 2), ("archaea", 2157), ("fungi", 4751), ("eukaryotes", 2759), ("viruses", 10239))
NOT_IN_GROUP = "other"
UNCLASSIFIED = "unclassified"
ORDER = tuple(key for key, _ in GROUPS) + (NOT_IN_GROUP, UNCLASSIFIED)


def has_lineage(db: sqlite3.Connection) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lineage'").fetchone() is not None


def assigned_groups(db: sqlite3.Connection) -> dict[int, str]:
    """Group of every assigned taxid, by walking its stored lineage."""
    parents = dict(db.execute("SELECT taxid, parent FROM lineage"))
    markers = {taxid: key for key, taxid in GROUPS}
    result = {}
    for (taxid,) in db.execute("SELECT taxid FROM taxa_detail"):
        found, node, seen = [], taxid, set()
        while node in parents and node not in seen:
            seen.add(node)
            if node in markers:
                found.append(markers[node])
            if parents[node] == node:
                break
            node = parents[node]
        result[taxid] = next((key for key, _ in GROUPS if key in found), NOT_IN_GROUP)
    return result


def group_summary(db: sqlite3.Connection, unclassified: int | None = None) -> list[dict]:
    """One row per group (also empty ones), in a fixed order.

    unclassified: the count the report already holds; without it the objects
    table is scanned (seconds on tens of millions of reads, on the window thread)."""
    groups = assigned_groups(db)
    counts = {key: {"objects": 0, "taxa": 0} for key in ORDER}
    for taxid, objects in db.execute("SELECT taxid, objects FROM taxa_detail"):
        entry = counts[groups[taxid]]
        entry["objects"] += objects
        entry["taxa"] += 1
    counts[UNCLASSIFIED]["objects"] = (unclassified if isinstance(unclassified, int) and not isinstance(unclassified, bool)
                                       else db.execute("SELECT count(*) FROM objects WHERE status != 'C'").fetchone()[0])
    return [{"group": key, **counts[key]} for key in ORDER]


def group_taxa(db: sqlite3.Connection, group: str, limit: int = 1000) -> list[dict]:
    """Assigned taxa of one group, most objects first."""
    groups = assigned_groups(db)
    wanted = [taxid for taxid, key in groups.items() if key == group]
    rows = []
    for start in range(0, len(wanted), 500):
        chunk = wanted[start:start + 500]
        rows += db.execute(f"SELECT taxid, objects, rank, name, path FROM taxa_detail WHERE taxid IN "
                           f"({','.join('?' * len(chunk))})", chunk).fetchall()
    rows.sort(key=lambda row: (-row[1], row[0]))
    return [{"taxid": taxid, "objects": objects, "rank": rank, "name": name, "path": path}
            for taxid, objects, rank, name, path in rows[:limit]]
