"""Inclusive LCA, with malformed/incomplete taxonomies rejected explicitly."""

from pathlib import Path


class Taxonomy:
    def __init__(self, parents: dict[int, int]):
        self.parents = parents
        if parents.get(1) != 1:
            raise ValueError("Taxonomy must contain root 1 -> 1")
        for node, parent in parents.items():
            if node < 1 or parent not in parents:
                raise ValueError(f"Missing/invalid taxonomy parent for {node}")

    @classmethod
    def from_nodes(cls, path: str | Path) -> "Taxonomy":
        parents = {}
        with Path(path).open(encoding="utf-8") as stream:
            for number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                fields = line.split("|")
                try:
                    node, parent = int(fields[0].strip()), int(fields[1].strip())
                    if not "0" <= line[0] <= "9":
                        raise ValueError("Kaiju passes over a row whose number does not stand at its beginning")
                except (ValueError, IndexError) as error:
                    raise ValueError(f"Malformed nodes.dmp line {number}") from error
                if node in parents:
                    raise ValueError(f"Duplicate taxonomy node {node}")
                parents[node] = parent
        return cls(parents)

    def lineage(self, taxid: int) -> list[int]:
        if taxid not in self.parents:
            raise ValueError(f"Taxid {taxid} absent from pinned taxonomy")
        result = []
        seen = set()
        while taxid not in seen:
            seen.add(taxid)
            result.append(taxid)
            parent = self.parents[taxid]
            if parent == taxid:
                if taxid != 1:
                    raise ValueError(f"Taxonomy contains disconnected root {taxid}")
                return result
            taxid = parent
        raise ValueError(f"Taxonomy cycle at {taxid}")

    @classmethod
    def from_index(cls, path: str | Path) -> "Taxonomy":
        """The same taxonomy from an indexed copy (results.taxonomy_cache): the
        whole-tree check was done when it was built; parents are read on demand."""
        import sqlite3
        db = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, check_same_thread=False)
        error = db.execute("SELECT value FROM meta WHERE key='tree_error'").fetchone()
        if error is None:
            db.close()
            raise ValueError("Taxonomy index lacks its whole-tree check")
        if error[0] is not None:
            db.close()
            raise ValueError(error[0])
        taxonomy = cls.__new__(cls)
        taxonomy.parents = _IndexedParents(db)
        return taxonomy

    def close(self) -> None:
        """Release an index connection (from_index); a no-op for a parsed nodes.dmp."""
        db = getattr(self.parents, "db", None)
        if db is not None:
            db.close()

    def lca(self, first: int, second: int) -> int:
        first_lineage = set(self.lineage(first))
        # Start at second itself. The upstream mergeOutputs do-loop skips it.
        for node in self.lineage(second):
            if node in first_lineage:
                return node
        raise ValueError("Taxonomy lineages have no common root")


class _IndexedParents:
    """node -> parent read from the index, remembered once read."""

    def __init__(self, db):
        self.db, self.known = db, {}

    def _get(self, node):
        if node not in self.known:
            row = self.db.execute("SELECT parent FROM nodes WHERE taxid=?", (node,)).fetchone()
            self.known[node] = None if row is None else row[0]
        return self.known[node]

    def __contains__(self, node):
        return self._get(node) is not None

    def __getitem__(self, node):
        parent = self._get(node)
        if parent is None:
            raise KeyError(node)
        return parent

    def get(self, node, default=None):
        parent = self._get(node)
        return default if parent is None else parent
