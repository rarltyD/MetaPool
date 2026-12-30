"""Organism groups of a finished report (NCBI identifiers for the group roots)."""
import json
from pathlib import Path
import tempfile
import unittest

from metapool.results.groups import group_summary, group_taxa, has_lineage
from metapool.results.report import _open_report, build_report

# taxid, parent, rank, name
TAXONOMY = [
    (1, 1, "no rank", "root"),
    (131567, 1, "no rank", "cellular organisms"),
    (2, 131567, "superkingdom", "Bacteria"),
    (562, 2, "species", "Escherichia coli"),
    (2157, 131567, "superkingdom", "Archaea"),
    (2759, 131567, "superkingdom", "Eukaryota"),
    (4751, 2759, "kingdom", "Fungi"),
    (4932, 4751, "species", "Saccharomyces cerevisiae"),
    (9606, 2759, "species", "Homo sapiens"),
    (10239, 1, "superkingdom", "Viruses"),
    (10710, 10239, "species", "Lambdavirus lambda"),
]


def make_report(root: Path, assignments: list[int]) -> Path:
    nodes, names = root / "nodes.dmp", root / "names.dmp"
    nodes.write_text("".join(f"{taxid}\t|\t{parent}\t|\t{rank}\t|\n" for taxid, parent, rank, _ in TAXONOMY),
                     encoding="utf-8")
    names.write_text("".join(f"{taxid}\t|\t{name}\t|\t\t|\tscientific name\t|\n" for taxid, _, _, name in TAXONOMY),
                     encoding="utf-8")
    with (root / "classification.tsv").open("w", encoding="utf-8") as out, \
            (root / "reads.jsonl").open("w", encoding="utf-8") as meta:
        for ordinal, taxid in enumerate(assignments, 1):
            object_id = f"mp{ordinal:012d}"
            out.write(f"C\t{object_id}\t{taxid}\t30\n" if taxid else f"U\t{object_id}\t0\n")
            meta.write(json.dumps({"id": object_id, "ordinal": ordinal, "header1": f"r{ordinal}",
                                   "header2": None}) + "\n")
    build_report(root / "classification.tsv", root / "reads.jsonl", root / "report", profile_mode="mem",
                 paired=False, names=names, nodes=nodes)
    return root / "report"


# E. coli x3, yeast x2, human, Fungi itself, lambda, cellular organisms, two unclassified.
ASSIGNMENTS = [562, 562, 562, 4932, 4932, 9606, 4751, 10710, 131567, 0, 0]


class GroupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="MetaPool группы ")
        self.report = make_report(Path(self.temp.name), ASSIGNMENTS)

    def tearDown(self):
        self.temp.cleanup()

    def test_each_object_lands_in_exactly_one_group(self):
        db = _open_report(self.report)
        try:
            self.assertTrue(has_lineage(db))
            summary = {row["group"]: (row["objects"], row["taxa"]) for row in group_summary(db)}
            # The report's own count gives the same summary without scanning objects.
            self.assertEqual(group_summary(db, summary["unclassified"][0]), group_summary(db))
            fungi = group_taxa(db, "fungi")
        finally:
            db.close()
        self.assertEqual(summary, {"bacteria": (3, 1), "archaea": (0, 0), "fungi": (3, 2), "eukaryotes": (1, 1),
                                   "viruses": (1, 1), "other": (1, 1), "unclassified": (2, 0)})
        self.assertEqual(sum(objects for objects, _ in summary.values()), len(ASSIGNMENTS))
        self.assertEqual([(row["taxid"], row["objects"]) for row in fungi], [(4932, 2), (4751, 1)])
        self.assertEqual(fungi[0]["name"], "Saccharomyces cerevisiae")


if __name__ == "__main__":
    unittest.main()
