import itertools
from pathlib import Path
import tempfile
import unittest

from metapool.engines.kaiju.output import OutputError, parse_line, parse_results
from metapool.results import ReductionError, compare_outputs, reduce_outputs
from metapool.results.evalue import GlobalEvalueFilter, kaiju_evalue
from metapool.results.taxonomy import Taxonomy


class ReducerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.nodes = self.root / "nodes.dmp"
        self.nodes.write_text("1\t|\t1\t|\n10\t|\t1\t|\n11\t|\t10\t|\n12\t|\t10\t|\n20\t|\t1\t|\n", encoding="utf-8")

    def tearDown(self):
        self.directory.cleanup()

    def output(self, name, text):
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_all_parts_all_orders_best_last_and_all_ties(self):
        parts = {
            "p1": self.output("p1.tsv", "C\tb\t11\t20\t20,\tignored,\nU\tc\t0\nC\ta\t11\t10\n"),
            "p2": self.output("p2.tsv", "C\ta\t12\t30\nC\tb\t10\t20\nU\tc\t0\n"),
            "p3": self.output("p3.tsv", "U\tc\t0\nC\ta\t20\t29\nC\tb\t12\t20\n"),
        }
        expected = "C\ta\t12\t30\nC\tb\t10\t20\nU\tc\t0\n"
        for number, order in enumerate(itertools.permutations(parts)):
            dest = self.root / f"out{number}.tsv"
            summary = reduce_outputs(parts, self.nodes, (x for x in ["a", "b", "c"]), order,
                                     dest, self.root / f"state{number}.sqlite")
            self.assertEqual((summary.objects, summary.classified, summary.parts), (3, 2, 3))
            self.assertEqual(dest.read_text(encoding="utf-8"), expected)

    def test_inclusive_lca_ancestor_order_and_root(self):
        taxonomy = Taxonomy.from_nodes(self.nodes)
        self.assertEqual(taxonomy.lca(11, 10), 10)
        self.assertEqual(taxonomy.lca(10, 11), 10)
        self.assertEqual(taxonomy.lca(11, 20), 1)

    def test_reject_incomplete_part_and_preserve_existing_result(self):
        dest = self.output("final.tsv", "existing result")
        short = self.output("short.tsv", "C\ta\t11\t10\n")
        with self.assertRaisesRegex(ReductionError, "expected 2"):
            reduce_outputs({"p": short}, self.nodes, ["a", "b"], ["p"], dest, self.root / "state")
        self.assertEqual(dest.read_text(encoding="utf-8"), "existing result")

    def test_last_part_failure_never_publishes_accumulated_partial_result(self):
        first = self.output("first.tsv", "C\ta\t11\t30\nC\tb\t12\t20\n")
        last = self.output("last.tsv", "C\ta\t20\t40\n")
        dest = self.root / "final.tsv"
        with self.assertRaisesRegex(ReductionError, "expected 2"):
            reduce_outputs({"first": first, "last": last}, self.nodes, ["a", "b"],
                           ["first", "last"], dest, self.root / "state")
        self.assertFalse(dest.exists())
        self.assertTrue((self.root / "state").exists())
        with self.assertRaisesRegex(ReductionError, "implicit resume"):
            reduce_outputs({"first": first, "last": last}, self.nodes, ["a", "b"],
                           ["first", "last"], dest, self.root / "state")

    def test_filter_failure_never_publishes_partial_result(self):
        first = self.output("first.tsv", "C\ta\t11\t30\nC\tb\t12\t20\n")
        filt = GlobalEvalueFilter(db_length=100, query_lengths={"a": 40})
        with self.assertRaisesRegex(ReductionError, "Missing E-value"):
            reduce_outputs({"first": first}, self.nodes, ["a", "b"], ["first"], self.root / "final",
                           self.root / "state", result_filter=filt)
        self.assertFalse((self.root / "final").exists())

    def test_reject_missing_unknown_duplicate_and_malformed(self):
        good = self.output("good.tsv", "U\ta\t0\n")
        with self.assertRaises(ReductionError):
            reduce_outputs({"p": good}, self.nodes, ["a"], ["p", "missing"], self.root / "o", self.root / "s")
        for number, text in enumerate(["U\tb\t0\n", "U\ta\t0\nU\ta\t0\n", "C\ta\t11\n", "\n"]):
            with self.assertRaises(ReductionError):
                reduce_outputs({"p": self.output(f"bad{number}", text)}, self.nodes,
                               ["a"], ["p"], self.root / "o", self.root / f"s{number}")

    def test_duplicate_input_names_require_distinct_canonical_ids(self):
        with self.assertRaisesRegex(ReductionError, "Duplicate expected"):
            reduce_outputs({"p": self.output("p", "U\ta\t0\n")}, self.nodes,
                           ["a", "a"], ["p"], self.root / "o", self.root / "s")

    def test_parser_does_not_rebuild_taxid_from_diagnostics(self):
        result = parse_line("C\ta\t10\t31\t11,12,20,\taccessions,\n")
        self.assertEqual(result.fields(), ("C", 10, 31))
        for value in ("C\ta\t10\t2.5\n", "U\ta\t10\n", "C\ta\t0\t3\n"):
            with self.assertRaises(OutputError):
                parse_line(value)

    def test_a_cut_last_record_is_refused(self):
        # a full disk cuts "123" to "12", which every other check takes for a taxid
        cut = self.output("cut", "C\ta\t10\t123\nC\tb\t20\t12")
        with self.assertRaisesRegex(OutputError, "not terminated"):
            list(parse_results(cut))
        with self.assertRaises(ReductionError):
            reduce_outputs({"p": cut}, self.nodes, ["a", "b"], ["p"], self.root / "o", self.root / "s")
        whole = self.root / "crlf.tsv"
        whole.write_bytes(b"C\ta\t10\t123\r\nU\tb\t0\r\n")
        self.assertEqual([row.fields() for row in parse_results(whole)], [("C", 10, 123), ("U", 0, 0)])

    def test_compare_reports_status_taxid_metric_and_missing_objects(self):
        first = self.output("first", "C\ta\t11\t20\nU\tb\t0\nC\tc\t12\t30\n")
        second = self.output("second", "C\tb\t11\t20\nC\ta\t12\t21\n")
        changes = compare_outputs(first, second)
        self.assertEqual([x.object_id for x in changes], ["a", "b", "c"])

    def test_global_evalue_preserves_boundary_and_rejects_just_over(self):
        import math
        boundary = kaiju_evalue(65, 1000.0, 100.0)
        result = parse_line("C\ta\t11\t65\n")
        accepted = GlobalEvalueFilter(db_length=1000.0, query_lengths={"a": 100.0}, max_evalue=boundary)
        rejected = GlobalEvalueFilter(db_length=1000.0, query_lengths={"a": 100.0},
                                      max_evalue=math.nextafter(boundary, 0.0))
        self.assertEqual(accepted(result).fields(), ("C", 11, 65))
        self.assertEqual(rejected(result).fields(), ("U", 0, 0))
        self.assertGreater(kaiju_evalue(65, 2000.0, 100.0), boundary)

    def test_global_context_can_filter_locally_classified_record(self):
        local = self.output("local", "C\ta\t11\t65\n")
        filt = GlobalEvalueFilter(db_length=1e9, query_lengths={"a": 100})
        reduce_outputs({"p": local}, self.nodes, ["a"], ["p"], self.root / "o",
                       self.root / "s", result_filter=filt)
        self.assertEqual((self.root / "o").read_text(), "U\ta\t0\n")

    def test_taxonomy_cycles_missing_taxids_and_disconnected_roots_fail(self):
        with self.assertRaises(ValueError):
            Taxonomy({1: 1, 2: 99})
        cyclic = Taxonomy({1: 1, 2: 3, 3: 2})
        with self.assertRaises(ValueError):
            cyclic.lca(2, 1)
        with self.assertRaises(ValueError):
            Taxonomy({1: 1, 2: 2}).lca(1, 2)


if __name__ == "__main__":
    unittest.main()
