import csv
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import no_boxes  # noqa: F401  (a message box nobody expects fails the test)
from metapool.results import taxonomy_cache
from metapool.results.report import ReportError, build_report, report_has_ranks, search_taxa
from test_tables import bar_of, longest_bar

# taxid, parent, rank, scientific name (None: absent from names.dmp)
NODES = [
    (1, 1, "no rank", "root"), (2, 1, "superkingdom", "Bacteria"), (10, 2, "phylum", "P1"),
    (11, 10, "class", "C1"), (12, 11, "order", "O1"), (13, 12, "family", "F1"),
    (14, 13, "genus", "G1"), (15, 14, "species", "S1"), (16, 14, "species", None),
    (20, 10, "no rank", "NR"), (21, 20, "genus", "G2"),
    (30, 1, "domain", "Archaea"), (31, 30, "species", "A1"),
    (10239, 1, "superkingdom", "Viruses"), (10240, 10239, "species", "V1"),
]
# Assigned taxa: two S1, one unnamed S2, G1, G2 (under a no-rank node),
# a virus, the phylum itself, an archaeal species and one unclassified.
RESULTS = ["C\tmp1\t15\t40", "C\tmp2\t15\t41", "C\tmp3\t16\t42", "C\tmp4\t14\t43", "C\tmp5\t21\t44",
           "C\tmp6\t10240\t45", "C\tmp7\t10\t46", "U\tmp8\t0", "C\tmp9\t31\t47"]


class RankFixture:
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="MetaPool ранги ")
        self.root = Path(self.temp.name).resolve()
        self.nodes = self.root / "nodes.dmp"
        self.nodes.write_text("".join(f"{t}\t|\t{p}\t|\t{r}\t|\t\n" for t, p, r, _ in NODES), encoding="utf-8")
        self.names = self.root / "names.dmp"
        self.names.write_text("".join(f"{t}\t|\t{n}\t|\t\t|\tscientific name\t|\n" for t, _, _, n in NODES if n)
                              + "15\t|\tLater duplicate\t|\t\t|\tscientific name\t|\n"
                              + "14\t|\tG1 synonym\t|\t\t|\tsynonym\t|\n", encoding="utf-8")
        self.metadata = self.root / "reads.jsonl"
        self.metadata.write_text("".join(json.dumps({"id": f"mp{i}", "ordinal": i, "header1": f"r{i}", "header2": None}) + "\n"
                                         for i in range(1, 10)), encoding="utf-8")
        self.result = self.root / "classification.tsv"
        self.result.write_text("\n".join(RESULTS) + "\n", encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def build(self, name="report", **extra):
        return build_report(self.result, self.metadata, self.root / name, profile_mode="mem", paired=False,
                            names=self.names, nodes=self.nodes, **extra)

    def rank_rows(self, report, rank):
        with (report / "ranks" / f"{rank}.tsv").open(encoding="utf-8", newline="") as stream:
            return [(row["taxid"], row["scientific_name"], int(row["objects"]))
                    for row in csv.DictReader(stream, delimiter="\t")]


class RankTests(RankFixture, unittest.TestCase):
    def test_rank_summaries_follow_kaiju2table_counting(self):
        report = self.build()
        self.assertEqual(self.rank_rows(report, "species"), [
            ("15", "S1", 2), ("16", "taxonid:16", 1), ("31", "A1", 1),
            ("10239", "Viruses", 1), ("NA", "cannot be assigned to a (non-viral) species", 3),
            ("NA", "unclassified", 1)])
        self.assertEqual(self.rank_rows(report, "genus"), [
            ("14", "G1", 4), ("21", "G2", 1), ("10239", "Viruses", 1),
            ("NA", "cannot be assigned to a (non-viral) genus", 2), ("NA", "unclassified", 1)])
        self.assertEqual(self.rank_rows(report, "phylum")[:2], [
            ("10", "P1", 6), ("10239", "Viruses", 1)])
        self.assertEqual(self.rank_rows(report, "phylum")[2][2], 1)
        for rank in ("phylum", "class", "order", "family", "genus", "species"):
            self.assertEqual(sum(count for _, _, count in self.rank_rows(report, rank)), 9, rank)

    def test_a_taxon_under_another_of_its_rank_is_counted_for_both(self):
        # 1.0: no such taxon is in NCBI's taxonomy, but one's own may have it. The finished job was refused at its last step.
        text = self.nodes.read_text(encoding="utf-8").replace("13\t|\t12\t|\tfamily", "13\t|\t12\t|\torder")
        self.nodes.write_text(text, encoding="utf-8")
        report = self.build()
        self.assertEqual(self.rank_rows(report, "order"), [
            ("12", "O1", 4), ("13", "F1", 4), ("10239", "Viruses", 1),
            ("NA", "cannot be assigned to a (non-viral) order", 3), ("NA", "unclassified", 1)])
        self.assertEqual(sum(count for _, _, count in self.rank_rows(report, "species")), 9)

    def test_paths_names_and_rank_columns_match_add_taxon_names(self):
        report = self.build()
        with (report / "objects.tsv").open(encoding="utf-8", newline="") as stream:
            objects = {row["object_id"]: row for row in csv.DictReader(stream, delimiter="\t")}
        self.assertEqual(objects["mp1"]["taxon_name"], "S1")
        self.assertEqual(objects["mp1"]["taxon_path"], "Bacteria; P1; C1; O1; F1; G1; S1; ")
        self.assertEqual(objects["mp5"]["taxon_path"], "Bacteria; P1; NR; G2; ")
        self.assertEqual(objects["mp3"]["taxon_name"], "taxonid:16")
        self.assertEqual((objects["mp8"]["status"], objects["mp8"]["taxon_name"]), ("U", ""))
        with (report / "taxa_detail.tsv").open(encoding="utf-8", newline="") as stream:
            detail = {row["taxid"]: row for row in csv.DictReader(stream, delimiter="\t")}
        self.assertEqual((detail["21"]["genus"], detail["21"]["class"], detail["21"]["species"]), ("G2", "NA", "NA"))
        self.assertEqual((detail["31"]["superkingdom"], detail["31"]["species"]), ("Archaea", "A1"))
        summary = json.loads((report / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["taxonomy_tables"]["viral_objects"], 1)
        self.assertIn("ranks/genus.tsv", (report / "report.html").read_text(encoding="utf-8"))
        self.assertFalse(list(report.rglob(".nodes-staging*")))

    def test_search_sort_and_expanded_viruses(self):
        report = self.build()
        self.assertTrue(report_has_ranks(report))
        rows, total = search_taxa(report, rank="final", search="s1")
        self.assertEqual(([row["taxid"] for row in rows], total), ([15], 1))
        rows, total = search_taxa(report, rank="final", search="Bacteria", sort="name", descending=False)
        self.assertEqual([row["name"] for row in rows], ["G1", "G2", "P1", "S1", "taxonid:16"])
        self.assertEqual(search_taxa(report, rank="final", search="21")[0][0]["name"], "G2")
        self.assertEqual(search_taxa(report, rank="final", search="100%_x")[1], 0)
        rows, total = search_taxa(report, rank="genus", sort="objects")
        self.assertEqual([(row["taxid"], row["objects"]) for row in rows], [(14, 4), (21, 1)])
        rows, _ = search_taxa(report, rank="genus", expand_viruses=True)
        self.assertIn((10240, 1), [(row["taxid"], row["objects"]) for row in rows])
        rows, total = search_taxa(report, rank="final", offset=2, limit=2)
        self.assertEqual((len(rows), total), (2, 7))

    def test_a_search_for_what_only_looks_like_a_number(self):
        # str.isdigit says yes to «²», which int() refuses, and SQLite holds 64 bits
        report = self.build()
        for text in ("²", "9" * 30, "١٥"):
            with self.subTest(text=text):
                self.assertEqual(search_taxa(report, rank="final", search=text), ([], 0))

    def test_a_cycle_in_nodes_is_an_error_not_an_endless_loop(self):
        # a walk that came back to its own start ended as if it had met a known node; the next loop never did
        text = self.nodes.read_text(encoding="utf-8").replace("2\t|\t1\t|\tsuperkingdom", "2\t|\t14\t|\tsuperkingdom")
        self.nodes.write_text(text, encoding="utf-8")
        with self.assertRaisesRegex(ReportError, "Taxonomy cycle"):
            self.build()
        self.assertFalse((self.root / "report").exists())

    def test_report_without_nodes_keeps_previous_layout(self):
        report = build_report(self.result, self.metadata, self.root / "plain", profile_mode="mem",
                              paired=False, names=self.names)
        self.assertFalse(report_has_ranks(report))
        self.assertFalse((report / "ranks").exists())
        with (report / "objects.tsv").open(encoding="utf-8") as stream:
            self.assertNotIn("taxon_path", stream.readline())
        rows, total = search_taxa(report, rank="final", search="g2")
        self.assertEqual(([row["taxid"] for row in rows], total), ([21], 1))
        with self.assertRaises(ValueError):
            search_taxa(report, rank="genus")

    def test_taxid_missing_from_nodes_never_publishes(self):
        self.result.write_text("\n".join(RESULTS[:-1] + ["C\tmp9\t999\t47"]) + "\n", encoding="utf-8")
        with self.assertRaisesRegex(ReportError, "999 absent"):
            self.build()
        self.assertFalse((self.root / "report").exists())

    def test_report_database_stays_small_and_readonly(self):
        report = self.build()
        db = sqlite3.connect(report / "results.sqlite")
        try:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertNotIn("nodes", tables)
            self.assertEqual(db.execute("SELECT count(*) FROM lineage").fetchone()[0], len(NODES))
        finally:
            db.close()


class CachedTaxonomyTests(RankFixture, unittest.TestCase):
    """The indexed nodes/names copy (taxonomy_cache) gives byte-identical reports."""

    def files(self, report):
        result = {}
        for path in sorted(report.rglob("*")):
            if path.is_file() and path.name != "results.sqlite":
                result[path.relative_to(report).as_posix()] = path.read_bytes()
        db = sqlite3.connect(report / "results.sqlite")
        try:
            result["results.sqlite"] = sorted(db.iterdump())
        finally:
            db.close()
        return result

    def test_cached_report_equals_parsed_report_and_reuses_the_index(self):
        cache = self.root / "cache"
        plain = self.build("plain")
        cached = self.build("cached", taxonomy_cache=cache)
        self.assertEqual(self.files(plain), self.files(cached))
        index = next(cache.glob("*/taxonomy.sqlite"))
        before = index.stat().st_mtime_ns, index.stat().st_ino
        again = self.build("again", taxonomy_cache=cache)
        self.assertEqual(self.files(plain), self.files(again))
        self.assertEqual((index.stat().st_mtime_ns, index.stat().st_ino), before)
        self.assertEqual(len(list(cache.iterdir())), 1)

    def test_changed_index_is_set_aside_and_rebuilt(self):
        cache = self.root / "cache"
        plain = self.build("plain")
        self.build("first", taxonomy_cache=cache)
        index = next(cache.glob("*/taxonomy.sqlite"))
        db = sqlite3.connect(index)
        db.execute("UPDATE names SET first='forged', last='forged'")
        db.commit()
        db.close()
        rebuilt = self.build("rebuilt", taxonomy_cache=cache)
        self.assertEqual(self.files(plain), self.files(rebuilt))
        self.assertEqual(len(list(cache.glob("*.set-aside-*"))), 1)

    def test_an_index_that_another_job_has_mended_meanwhile_stays(self):
        """Two jobs found it damaged; the slower one set the new index aside, and the other had lost it."""
        cache, mended = self.root / "cache", []
        nodes, names = self.root / "nodes.dmp", self.root / "names.dmp"
        index = taxonomy_cache.cached_taxonomy(nodes, names, cache)
        index.write_bytes(b"cut short")

        real, waiting = taxonomy_cache.set_aside, [True]

        def slower(folder, seen):
            if waiting:                 # this job found the damage too, and comes to it when another one has mended all
                waiting.clear()
                mended.append(taxonomy_cache.cached_taxonomy(nodes, names, cache).stat().st_ino)
            return real(folder, seen)
        with patch.object(taxonomy_cache, "set_aside", slower):
            self.assertEqual(taxonomy_cache.cached_taxonomy(nodes, names, cache), index)
        self.assertEqual([index.stat().st_ino], mended)
        self.assertEqual(sorted(path.name.partition(".")[2][:9] for path in cache.iterdir()), ["", "set-aside"])

    def test_the_index_another_job_publishes_in_this_instant_stays(self):
        """Published between two looks at the folder, it was set aside, and that job had lost its index."""
        from metapool.results.taxonomy_cache import cached_taxonomy
        cache, look, theirs = self.root / "cache", taxonomy_cache.folder_id, []

        def looked(folder):
            answer = look(folder)
            if not theirs:
                theirs.append(None)
                theirs[0] = cached_taxonomy(self.nodes, self.names, cache)
            return answer
        with patch.object(taxonomy_cache, "folder_id", looked):
            mine = cached_taxonomy(self.nodes, self.names, cache)
        self.assertEqual((mine, mine.is_file()), (theirs[0], True))
        self.assertEqual([path.name for path in cache.iterdir()], [mine.parent.name])

    def test_indexed_taxonomy_equals_parsed_nodes(self):
        from metapool.results.taxonomy import Taxonomy
        from metapool.results.taxonomy_cache import cached_taxonomy
        parsed = Taxonomy.from_nodes(self.nodes)
        indexed = Taxonomy.from_index(cached_taxonomy(self.nodes, self.names, self.root / "cache"))
        try:
            taxa = [t for t, _, _, _ in NODES]
            for first in taxa:
                self.assertEqual(indexed.lineage(first), parsed.lineage(first))
                for second in taxa:
                    self.assertEqual(indexed.lca(first, second), parsed.lca(first, second))
            for taxonomy in (parsed, indexed):
                with self.assertRaisesRegex(ValueError, "999 absent"):
                    taxonomy.lineage(999)
        finally:
            indexed.close()
        # The whole-tree check gives the parsed taxonomy's messages.
        for text, message in (("2\t|\t1\t|\tno rank\t|\n", "root 1 -> 1"),
                              ("1\t|\t1\t|\tno rank\t|\n5\t|\t7\t|\tspecies\t|\n6\t|\t1\t|\tgenus\t|\n",
                               "Missing/invalid taxonomy parent for 5")):
            self.nodes.write_text(text, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, message):
                Taxonomy.from_nodes(self.nodes)
            with self.assertRaisesRegex(ValueError, message):
                Taxonomy.from_index(cached_taxonomy(self.nodes, self.names, self.root / "cache"))

    def test_malformed_dumps_fail_with_the_same_messages(self):
        for target, text, message in ((self.names, "15\t|\tbroken\n", "Malformed names.dmp line 1"),
                                      (self.names, "x\t|\tS1\t|\t\t|\tscientific name\t|\n", "Invalid name taxid at line 1"),
                                      (self.nodes, "15\t|\n", "Malformed nodes.dmp line 1"),
                                      # Kaiju passes over such a row, with a warning: its common ancestors would be others
                                      (self.nodes, "1\t|\t1\t|\tno rank\t|\n 15\t|\t1\t|\tspecies\t|\n",
                                       "Malformed nodes.dmp line 2"),
                                      (self.nodes, "15\t|\t14\t|\tspecies\t|\n15\t|\t14\t|\tspecies\t|\n", "Duplicate taxonomy node")):
            original = target.read_text(encoding="utf-8")
            target.write_text(text, encoding="utf-8")
            try:
                for number, extra in enumerate(({}, {"taxonomy_cache": self.root / "cache"})):
                    with self.assertRaisesRegex(ReportError, message):
                        self.build(f"bad-{len(message)}-{number}", **extra)
            finally:
                target.write_text(original, encoding="utf-8")


class TaxaTabTests(RankFixture, unittest.TestCase):
    """Real Tk widgets of the results tab over a real report (no WSL)."""

    def setUp(self):
        super().setUp()
        import tkinter as tk
        from tkinter import ttk
        from metapool.gui import i18n
        from metapool.gui.app import MetaPoolApp
        i18n.set_language("ru")
        try:
            self.tk_root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display unavailable: {error}")
        self.tk_root.withdraw()
        app = MetaPoolApp.__new__(MetaPoolApp)
        app.root = self.tk_root
        app._busy = app._worker = None
        app.result_tab = ttk.Frame(self.tk_root)
        app.result_info = tk.StringVar(master=self.tk_root)
        app.export_kind = tk.StringVar(master=self.tk_root, value="Прочтения TSV")
        app.status = tk.StringVar(master=self.tk_root)
        app._build_result()
        work = tempfile.TemporaryDirectory(prefix="metapool-work-")
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        app.project_root = self.work
        app._report = {"report_path": str(self.build()), "objects": 9, "unclassified": 1}
        app._taxa_has_ranks = True
        self.app = app

    def tearDown(self):
        self.tk_root.destroy()
        super().tearDown()

    def rows(self):
        """(name, share, objects, rank, taxid, lineage) of each row on the page."""
        tree = self.app.taxa_tree
        return [(tree.item(item, "text"), *tree.item(item, "values")) for item in tree.get_children()]

    def bars(self):
        """The length of each taxon's bar."""
        tree = self.app.taxa_tree
        return {tree.set(item, "taxid"): bar_of(tree, item) for item in tree.get_children()}

    def test_levels_search_sort_and_denominator(self):
        app = self.app
        app._taxa_page(0)
        self.assertEqual(self.rows()[0][:5], ("S1", "22,222\u00a0%", "2", "species", "15"))
        self.assertIn("▼", app.taxa_tree.heading("objects", "text"))
        app._taxa_sort_by("name")
        self.assertEqual([row[0] for row in self.rows()],
                         ["A1", "G1", "G2", "P1", "S1", "taxonid:16", "V1"])
        self.assertIn("▲", app.taxa_tree.heading("#0", "text"))
        self.assertNotIn("▼", app.taxa_tree.heading("objects", "text"))
        app.taxa_search.set("bacteria")
        app._taxa_reset()
        self.assertEqual(len(self.rows()), 5)
        self.assertIn("(по запросу)", app.taxa_page_info.get())
        app.taxa_search.set("")
        app.taxa_rank.set("Род (genus)")
        app._taxa_sort_by("objects")
        self.assertEqual([(row[0], *row[2:5]) for row in self.rows()], [("G1", "4", "genus", "14"), ("G2", "1", "genus", "21")])
        self.assertIn("определены выше этого уровня: 2", app.taxa_footer.get())
        app.taxa_classified_only.set(True)
        app._taxa_page(0)
        self.assertEqual(self.rows()[0][1], "50,000\u00a0%")
        app.taxa_expand_viruses.set(True)
        app._taxa_reset()
        self.assertIn("10240", [row[4] for row in self.rows()])

    def test_a_search_typed_but_not_begun_starts_from_its_first_page(self):
        """«Next» after typing showed the second page of what was found: an empty one, «Taxa 0–2 of 1»."""
        app = self.app
        with patch("metapool.gui.app.TAXA_PAGE", 2):
            app._taxa_page(0)
            app.taxa_search.set("A1")
            app._taxa_page(2)
            self.assertEqual((app._taxa_offset, [row[0] for row in self.rows()]), (0, ["A1"]))
            app.taxa_search.set("")
            app._taxa_reset()
            app._taxa_page(2)
            self.assertEqual((app._taxa_offset, len(self.rows())), (2, 2))

    def test_the_bar_follows_the_share_and_the_chosen_row_shows_its_lineage(self):
        """The bar beside the share, and the whole lineage under the table."""
        app = self.app
        app._taxa_page(0)                                              # the page comes sorted by objects, descending
        self.assertEqual([row[2] for row in self.rows()], ["2"] + ["1"] * 6)
        self.assertEqual(list(self.bars().values()), [longest_bar()] + [round(longest_bar() / 2)] * 6)  # the largest takes all the room
        self.assertEqual(app.taxa_lineage.get(), "")
        first = app.taxa_tree.get_children()[0]
        app.taxa_tree.selection_set(first)
        app._taxa_selected()
        self.assertIn(app.taxa_tree.set(first, "path"), app.taxa_lineage.get())
        self.assertTrue(app.taxa_lineage.get().startswith("\u0422\u0430\u043a\u0441\u043e\u043d\u043e\u043c\u0438\u0447\u0435\u0441\u043a\u0438\u0439 \u043f\u0443\u0442\u044c: "))  # the column's own word, in Russian
        app._taxa_page(0)
        self.assertEqual(app.taxa_lineage.get(), "")                   # another page: nothing is chosen

    def test_a_taxon_has_one_bar_on_every_page_in_every_order_and_in_a_search(self):
        app = self.app
        app._taxa_page(0)
        bars = self.bars()
        with patch("metapool.gui.app.TAXA_PAGE", 2):
            app._taxa_page(2)                                          # the second page: one object each
            self.assertEqual(len(self.rows()), 2)
            self.assertEqual(self.bars(), {row[4]: bars[row[4]] for row in self.rows()})
        app._taxa_sort_by("name")
        self.assertEqual(self.bars(), bars)
        app.taxa_search.set("V1")
        app._taxa_reset()
        self.assertEqual([row[0] for row in self.rows()], ["V1"])
        self.assertEqual(self.bars(), {"10240": bars["10240"]})

    def test_the_note_of_the_chart_says_what_it_shows(self):
        """The Krona copy's box — the sample, the job, the database, the counts, MetaCleaner's count."""
        app = self.app
        app._report = dict(app._report, run_id="20261223-120000-abc", objects=9, classified=8, unclassified=1,
                           spec={"mode": "greedy_replay", "profile": {"mode": "greedy"}, "input1": "C:/reads/bee.fq",
                                 "database_root": "/home/metapool/databases/viruses_refseq_237"})
        app._result_cleaning = None
        lines = app._krona_note().splitlines()
        first = lines[0].split(", ")
        self.assertEqual((first[0], first[1], first[-2], first[-1]),
                         ("bee.fq", "2026-12-23 12:00", "20261223-120000-abc", "viruses_refseq_237"))
        self.assertTrue(first[2].startswith("Greedy"))
        self.assertEqual(lines[1:], ["Объектов: 9; классифицировано: 8; не классифицировано: 1."])
        app._result_cleaning = [{"records_before": 36, "removed": 27, "kept": 9, "paired": True}]
        lines = app._krona_note().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("27", lines[2])
        self.assertIn("75", lines[2])                                   # 27 of 36 removed
        app._report = dict(app._report, spec={"mode": "experimental_parts"})     # an old job: its warning goes along
        lines = app._krona_note().splitlines()
        self.assertTrue(lines[0].startswith("2026-12-23 12:00"))
        self.assertIn("Kaiju", lines[1])
        app._report = dict(app._report, spec={})                        # a result that knows no database and no reads
        self.assertEqual(app._krona_note().splitlines()[0], "2026-12-23 12:00, 20261223-120000-abc")

    def test_share_of_reads_before_cleaning(self):
        # a sample cleaned by MetaCleaner; 36 reads before, 9 left for MetaPool
        app = self.app
        app._taxa_page(0)
        self.assertIn("disabled", app.taxa_before_check.state())
        app._report["objects_before_cleaning"] = 36
        app._taxa_page(0)
        self.assertNotIn("disabled", app.taxa_before_check.state())
        app.taxa_before_cleaning.set(True)
        app._taxa_page(0)
        self.assertEqual(self.rows()[0][1], "5,556\u00a0%")  # 2 of 36
        app.taxa_classified_only.set(True)  # the check buttons exclude each other in the window
        app.taxa_before_cleaning.set(False)
        app._taxa_page(0)
        self.assertEqual(self.rows()[0][1], "25,000\u00a0%")  # 2 of 8 classified
        app._report.pop("objects_before_cleaning")
        app.taxa_classified_only.set(False)
        app.taxa_before_cleaning.set(True)
        app._taxa_page(0)  # no cleaning facts: the option goes off, the share is of MetaPool's input
        self.assertFalse(app.taxa_before_cleaning.get())
        self.assertEqual(self.rows()[0][1], "22,222\u00a0%")

    def test_krona_and_folder_buttons_follow_the_result(self):
        from unittest.mock import patch
        app = self.app
        report = Path(app._report["report_path"])
        self.assertEqual(app._results_root(), report.parent)
        krona = report.parent / "kaiju" / "krona.html"
        krona.parent.mkdir()
        krona.write_text("<html></html>", encoding="utf-8")
        app._report["krona_html"] = str(krona)
        with patch("metapool.gui.app.open_path") as opened:
            app._open_krona()
        shown = Path(opened.call_args[0][0])
        self.assertEqual(shown, self.work / "work" / "krona" / "run_all.html")
        self.assertIn("<b>MetaPool</b>", shown.read_text(encoding="utf-8"))
        self.assertEqual(krona.read_text(encoding="utf-8"), "<html></html>")   # the chart of the results folder
        krona.write_text("<html>" + "x" * 1024 + "</html>", encoding="utf-8")
        from metapool.results import krona_note
        with patch.object(krona_note, "NOTE_LIMIT_BYTES", 16), patch("metapool.gui.app.open_path") as opened:
            app._open_krona()                                   # too large to copy: the chart itself opens
        opened.assert_called_once_with(krona)
        captured = []
        app._background = lambda action, kind: captured.append((kind, action()))
        # The report lives directly in self.root; save outside of it.
        outside = tempfile.TemporaryDirectory(prefix="MetaPool сохранено ")
        self.addCleanup(outside.cleanup)
        target = Path(outside.name)
        app._report["run_id"] = "run-x"

        def chosen(**_):        # while the dialog is open the window goes on: another result comes into sight
            app._report = dict(app._report, run_id="run-y")
            return str(target)
        with patch("metapool.gui.app.filedialog.askdirectory", chosen):
            app.save_results_folder()
            app._busy = True    # and something else can have begun
            with patch("metapool.gui.app.messagebox.showinfo") as told:
                app.save_results_folder()
            app._busy = False
        self.assertEqual((told.call_count, len(captured)), (1, 1))
        kind, folder = captured[0]
        self.assertEqual((kind, Path(folder).name), ("results_folder", "MetaPool_run-x"))
        self.assertTrue((Path(folder) / "krona.html").is_file())
        app._clear_result("x")
        self.assertTrue(app.krona_button.instate(["disabled"]) and app.save_folder_button.instate(["disabled"]))

    def test_rank_exports_use_report_files(self):
        from unittest.mock import patch
        app = self.app
        app._view_result = Path(app._report["report_path"]) / "objects.tsv"
        captured = []
        app._background = lambda action, kind: captured.append(action())
        target = self.root / "genus export.tsv"
        app.taxa_rank.set("Род (genus)")
        app.export_kind.set("Сводка выбранного уровня TSV")
        with patch("metapool.gui.app.filedialog.asksaveasfilename", return_value=str(target)):
            app.export()
        self.assertEqual(target.read_bytes(),
                         (Path(app._report["report_path"]) / "ranks" / "genus.tsv").read_bytes())
        app.taxa_rank.set("Итоговые таксоны")
        with patch("metapool.gui.app.messagebox.showinfo") as info, \
                patch("metapool.gui.app.filedialog.asksaveasfilename") as ask:
            app.export()
        info.assert_called_once()
        ask.assert_not_called()


if __name__ == "__main__":
    unittest.main()
