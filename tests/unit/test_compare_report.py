"""The sample comparison folder: joined taxon tree, colours, the comparative Krona and the report.

Reports are made by report.build_report from Kaiju-style lines and a small taxonomy, as a real
analysis makes them; the comparison only reads them.
"""
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)
from metapool.gui import i18n
from metapool.results import compare_report
from metapool.results.compare import compare, read_profile
from metapool.results.compare_chart import CHART_JS, embed_json
from metapool.results.compare_report import TEXTS, comparisons_folder, write_comparison
from metapool.results.compare_tree import (BLUE, BLUISH_GREEN, GREY, GROUP_COLOURS, ORANGE, REDDISH_PURPLE, SKY_BLUE,
                                           VERMILLION, SampleTree, fold_bin, fold_colours, join_trees, read_tree,
                                           series_colours, to_oklab)
from metapool.results.report import build_report

# taxid, parent, rank, scientific name: fish and the water they lived in
NODES = [
    (1, 1, "no rank", "root"), (131567, 1, "no rank", "cellular organisms"), (2, 131567, "superkingdom", "Bacteria"),
    (1224, 2, "phylum", "Pseudomonadota"), (1236, 1224, "class", "Gammaproteobacteria"),
    (135624, 1236, "order", "Aeromonadales"), (84642, 135624, "family", "Aeromonadaceae"),
    (642, 84642, "genus", "Aeromonas"), (644, 642, "species", "Aeromonas hydrophila"),
    (28216, 1224, "class", "Betaproteobacteria"), (80840, 28216, "order", "Burkholderiales"),
    (119060, 80840, "family", "Burkholderiaceae"), (44013, 119060, "genus", "Polynucleobacter"),
    (976, 2, "phylum", "Bacteroidota"), (117743, 976, "class", "Flavobacteriia"),
    (200644, 117743, "order", "Flavobacteriales"), (49546, 200644, "family", "Flavobacteriaceae"),
    (237, 49546, "genus", "Flavobacterium"), (1117, 2, "phylum", "Cyanobacteriota"),
    (1890424, 1117, "order", "Synechococcales"), (1890426, 1890424, "family", "Synechococcaceae"),
    (1129, 1890426, "genus", "Synechococcus"), (10239, 1, "superkingdom", "Viruses"),
    (2731619, 10239, "class", "Caudoviricetes"),
]
FISH = ({644: 300, 642: 100, 44013: 10, 237: 120, 2731619: 20, 2: 10}, 440)       # 1000 reads
WATER = ({642: 15, 44013: 140, 237: 50, 1129: 110, 2731619: 90, 2: 20}, 575)      # 1000 reads
FISH2 = ({644: 250, 642: 100, 44013: 8, 237: 90, 1129: 1, 2731619: 15}, 336)      # 800 reads


def write_taxonomy(root: Path) -> tuple[Path, Path]:
    nodes, names = root / "nodes.dmp", root / "names.dmp"
    nodes.write_text("".join(f"{t}\t|\t{p}\t|\t{r}\t|\t\n" for t, p, r, _ in NODES), encoding="utf-8")
    names.write_text("".join(f"{t}\t|\t{n}\t|\t\t|\tscientific name\t|\n" for t, _, _, n in NODES), encoding="utf-8")
    return nodes, names


def build_sample(folder: Path, sample: tuple[dict[int, int], int], nodes: Path | None, names: Path | None, *,
                 paired: bool = False) -> Path:
    """folder/report of a finished analysis of these reads (report.build_report)."""
    counts, unclassified = sample
    folder.mkdir(parents=True, exist_ok=True)
    lines, number = [], 0
    for taxid, count in counts.items():
        for _ in range(count):
            number += 1
            lines.append(f"C\tmp{number}\t{taxid}\t{30 + number % 20}")
    for _ in range(unclassified):
        number += 1
        lines.append(f"U\tmp{number}\t0")
    (folder / "classification.tsv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (folder / "reads.jsonl").write_text("".join(json.dumps({"id": f"mp{k}", "ordinal": k, "header1": f"r{k}",
                                                            "header2": f"r{k}/2" if paired else None}) + "\n"
                                                for k in range(1, number + 1)), encoding="utf-8")
    return build_report(folder / "classification.tsv", folder / "reads.jsonl", folder / "report", profile_mode="mem",
                        paired=paired, names=names, nodes=nodes)


class Reports:
    """Fish, water and a second fish as real report folders, once for the class."""

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="MetaPool сравнение ")
        cls.root = Path(cls.temp.name)
        cls.nodes, cls.names = write_taxonomy(cls.root)
        cls.reports = {label: build_sample(cls.root / label, sample, cls.nodes, cls.names)
                       for label, sample in (("fish", FISH), ("water", WATER), ("fish 2", FISH2))}

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def result(self, samples, controls=(), rank="genus"):
        return compare([read_profile(self.reports[label], rank, label) for label in samples],
                       [read_profile(self.reports[label], rank, label) for label in controls])

    def write(self, samples, controls=(), *, parent=None, now=None, **extra):
        labels = list(samples) + list(controls)
        return write_comparison(parent or self.root / "comparisons", result=self.result(samples, controls),
                                reports=[self.reports[label] for label in labels],
                                sources=[{"run_id": f"run-{label}", "sample": 1, "started": "2026-11-29 10:00"}
                                         for label in labels], rank="genus", rank_label="Genus",
                                version="1.0", now=now, **extra)


def page_data(page: Path) -> dict:
    text = page.read_text(encoding="utf-8")
    found = re.search(r'<script type="application/json" id="mp-data">(.*?)</script>', text, re.S)
    return json.loads(found.group(1))


class TreeTests(Reports, unittest.TestCase):
    def test_every_node_has_the_clade_total_of_each_sample(self):
        tree = join_trees([read_tree(self.reports["fish"], "fish"), read_tree(self.reports["water"], "water")])
        at = {taxid: index for index, taxid in enumerate(tree.taxid) if taxid}
        self.assertEqual(tree.counts[0], [1000, 1000])                 # the centre: every read
        self.assertEqual(tree.counts[at["642"]], [400, 15])            # genus with its species
        self.assertEqual(tree.counts[at["1129"]], [0, 110])            # only in the water
        self.assertEqual(tree.counts[at["2"]], [540, 335])             # Bacteria with the reads at Bacteria itself
        self.assertEqual(tree.counts[at["10239"]], [20, 90])
        unclassified = tree.name.index("Unclassified")
        self.assertEqual((tree.parent[unclassified], tree.counts[unclassified]), (0, [440, 575]))
        self.assertNotIn("1", tree.taxid)                              # the NCBI root is the centre
        self.assertEqual(tree.parent[at["131567"]], 0)
        self.assertTrue(all(parent < index for index, parent in enumerate(tree.parent) if index))
        for index in range(1, len(tree.taxid)):                        # a node holds at least its children
            below = [child for child, parent in enumerate(tree.parent) if parent == index]
            for sample in (0, 1):
                self.assertGreaterEqual(tree.counts[index][sample], sum(tree.counts[c][sample] for c in below))
        self.assertEqual(tree.conflicts, 0)

    def test_a_parent_that_differs_keeps_the_first_and_is_counted(self):
        first = SampleTree("a", 10, 10, "read", {1: 1, 2: 1, 3: 2}, {1: "no rank", 2: "genus", 3: "species"},
                           {1: "root", 2: "G", 3: "S"}, {3: 10})
        second = SampleTree("b", 10, 10, "read", {1: 1, 4: 1, 3: 4}, {1: "no rank", 4: "genus", 3: "species"},
                            {1: "root", 4: "H", 3: "S"}, {3: 6, 4: 4})
        tree = join_trees([first, second])
        self.assertEqual(tree.conflicts, 1)
        species = tree.taxid.index("3")
        self.assertEqual(tree.taxid[tree.parent[species]], "2")       # the first sample's parent
        self.assertEqual(tree.counts[tree.taxid.index("2")], [10, 6])
        self.assertEqual(tree.counts[tree.taxid.index("4")], [0, 4])
        self.assertNotIn("Unclassified", tree.name)                    # every read classified

    def test_a_name_or_a_rank_that_differs_is_counted_too(self):
        """Two databases can call one taxid by two names: the chart shows the first, so it has to say so."""
        def tree(name, rank):
            return SampleTree(name, 10, 10, "read", {1: 1, 42: 1}, {1: "no rank", 42: rank}, {1: "root", 42: name}, {42: 10})
        for second in (tree("Beta", "genus"), tree("Alpha", "no rank")):
            joined = join_trees([tree("Alpha", "genus"), second])
            self.assertEqual((joined.conflicts, joined.name[1], joined.rank[1]), (1, "Alpha", "genus"))

    def test_a_cycle_is_refused(self):
        looped = SampleTree("a", 5, 5, "read", {1: 1, 2: 3, 3: 2}, {1: "", 2: "", 3: ""}, {1: "r", 2: "x", 3: "y"},
                            {2: 5})
        with self.assertRaisesRegex(ValueError, "cycle"):
            join_trees([looped])

    def test_a_report_without_lineages_is_refused(self):
        plain = build_sample(self.root / "plain", FISH, None, self.names)
        with self.assertRaisesRegex(ValueError, "no lineages"):
            read_tree(plain, "plain")


class ColourTests(unittest.TestCase):
    def test_samples_warm_controls_cool_and_groups_beyond_three(self):
        self.assertEqual(series_colours(["sample", "control"]), ([VERMILLION, BLUE], "each"))
        self.assertEqual(series_colours(["sample", "sample", "sample"]), ([VERMILLION, BLUE, BLUISH_GREEN], "each"))
        self.assertEqual(series_colours(["sample", "control", "sample", "control", "sample"]),
                         ([VERMILLION, BLUE, ORANGE, SKY_BLUE, REDDISH_PURPLE], "each"))
        colours, mode = series_colours(["sample"] * 4 + ["control"])
        self.assertEqual((colours, mode), ([GROUP_COLOURS[0]] * 4 + [GROUP_COLOURS[1]], "groups"))
        self.assertEqual(series_colours(["sample"] * 6)[1], "each")
        self.assertEqual(series_colours(["sample"] * 7), ([None] * 7, None))
        with self.assertRaises(ValueError):
            series_colours(["sample", "other"])

    def test_fold_steps_and_their_colours(self):
        steps = {-9: 0, -3: 0, -2.5: 1, -2: 1, -1.5: 2, -1: 2, -0.99: 3, 0: 3, 0.99: 3, 1: 4, 1.99: 4, 2: 5, 3: 6, 9: 6}
        self.assertEqual({value: fold_bin(value) for value in steps}, steps)
        colours = fold_colours()
        self.assertEqual((len(colours), colours[0], colours[3], colours[6]), (7, BLUE, GREY, VERMILLION))
        lightness = [to_oklab(colour)[0] for colour in colours]
        self.assertLess(lightness[0], lightness[1])                    # each arm grows lighter towards grey
        self.assertLess(lightness[1], lightness[2])
        self.assertLess(lightness[2], lightness[3])
        self.assertGreater(lightness[3], lightness[4])
        self.assertGreater(lightness[4], lightness[5])
        self.assertGreater(lightness[5], lightness[6])


class FolderTests(Reports, unittest.TestCase):
    def test_the_folder_has_every_file_with_its_sha256(self):
        folder = self.write(["fish"], ["water"], parent=self.root / "files", now=datetime(2026, 11, 29, 14, 3, 12))
        self.assertEqual(folder.name, "2026-11-29_14-03-12_genus")
        self.assertEqual(sorted(path.name for path in folder.iterdir()),
                         ["README.txt", "comparison.json", "comparison_genus.csv", "comparison_genus.tsv", "krona.html",
                          "report.html"])
        record = json.loads((folder / "comparison.json").read_text(encoding="utf-8"))
        for name, entry in record["files"].items():
            self.assertEqual(entry["sha256"], hashlib.sha256((folder / name).read_bytes()).hexdigest(), name)
        self.assertEqual([item["summary_sha256"] for item in record["samples"]],
                         [hashlib.sha256((self.reports[label] / "summary.json").read_bytes()).hexdigest()
                          for label in ("fish", "water")])
        self.assertEqual([(item["label"], item["role"], item["colour"]) for item in record["samples"]],
                         [("fish", "sample", VERMILLION), ("water", "control", BLUE)])
        self.assertEqual((record["level"], record["controlled"], record["chart"]["made"]), ("genus", True, True))
        self.assertEqual([path.name for path in folder.parent.iterdir()], [folder.name])  # no hidden leftovers
        self.assertTrue((folder / "comparison_genus.tsv").read_text(encoding="utf-8").startswith("# samples: fish"))

    def test_a_second_comparison_never_replaces_the_first(self):
        parent, now = self.root / "twice", datetime(2026, 11, 29, 15, 0, 0)
        first = self.write(["fish"], ["water"], parent=parent, now=now)
        second = self.write(["fish"], ["water"], parent=parent, now=now)
        self.assertEqual((first.name, second.name), ("2026-11-29_15-00-00_genus", "2026-11-29_15-00-00_genus_2"))

    def test_a_folder_made_in_this_very_instant_is_not_replaced(self):
        parent, now, rename = self.root / "at once", datetime(2026, 11, 29, 15, 0, 0), compare_report.rename_new

        def taken_first(source, target):
            if not list(parent.glob("2026*")):
                Path(target).mkdir()
            rename(source, target)
        with patch.object(compare_report, "rename_new", taken_first):
            folder = self.write(["fish"], ["water"], parent=parent, now=now)
        self.assertEqual(folder.name, "2026-11-29_15-00-00_genus_2")
        self.assertEqual(list((parent / "2026-11-29_15-00-00_genus").iterdir()), [])

    def test_the_pages_are_self_contained_and_carry_the_data(self):
        folder = self.write(["fish", "fish 2"], ["water"])
        for name in ("report.html", "krona.html"):
            text = (folder / name).read_text(encoding="utf-8")
            self.assertNotRegex(text, r"""(src|href)\s*=\s*["']?(https?:)?//""", name)  # nothing from the internet
            self.assertNotIn("<link", text)
            self.assertEqual(text.count("</script>"), 2, name)          # the data and the script, nothing else
        data = page_data(folder / "report.html")
        self.assertEqual([item["label"] for item in data["series"]], ["fish", "fish 2", "water"])
        self.assertEqual([item["color"] for item in data["series"]], [VERMILLION, ORANGE, BLUE])
        self.assertTrue(data["each"])
        self.assertEqual([group["members"] for group in data["groups"]], [[0, 1], [2]])
        self.assertEqual((data["fold"]["first"]["label"], data["fold"]["second"]["label"]), ("Samples", "water"))
        self.assertEqual(data["tree"]["counts"][0], [1000, 800, 1000])
        self.assertEqual(len(data["table"]["rows"]), len(self.result(["fish", "fish 2"], ["water"])["rows"]))
        self.assertNotIn("table", page_data(folder / "krona.html"))
        self.assertEqual(set(data["texts"]), set(TEXTS))

    def test_a_label_cannot_break_out_of_the_page(self):
        evil = "fish</script><img src=x onerror=alert(1)>&amp;"
        result = compare([read_profile(self.reports["fish"], "genus", evil)],
                         [read_profile(self.reports["water"], "genus", "water")])
        folder = write_comparison(self.root / "evil", result=result,
                                  reports=[self.reports["fish"], self.reports["water"]],
                                  sources=[{}, {}], rank="genus", rank_label="Genus")
        text = (folder / "report.html").read_text(encoding="utf-8")
        self.assertEqual(text.count("</script>"), 2)
        self.assertNotIn("<img src=x", text)
        self.assertEqual(page_data(folder / "report.html")["series"][0]["label"], evil)
        self.assertIn("\\u003c/script\\u003e", embed_json({"label": "</script>"}))

    def test_one_infinite_ratio_is_null_in_the_page(self):
        folder = self.write(["water"], ["fish"])                       # Synechococcus: only in the "samples"
        rows = {row["t"]: row for row in page_data(folder / "report.html")["table"]["rows"]}
        self.assertEqual((rows["1129"]["c"], rows["1129"]["x"]), ("only_sample", None))
        self.assertTrue(math.isclose(rows["642"]["x"], 0.0375, rel_tol=1e-9))

    def test_samples_without_a_control(self):
        folder = self.write(["fish", "water", "fish 2"])
        data = page_data(folder / "report.html")
        self.assertFalse(data["table"]["controlled"])
        self.assertIsNone(data["groups"])
        self.assertIsNone(data["fold"])                                # three samples: no two groups to divide
        self.assertEqual([item["color"] for item in data["series"]], [VERMILLION, BLUE, BLUISH_GREEN])
        two = page_data(self.write(["fish", "water"]) / "krona.html")
        self.assertEqual((two["fold"]["first"]["label"], two["fold"]["second"]["label"]), ("fish", "water"))
        self.assertEqual(two["fold"]["first"]["more"], "more in fish")

    def test_more_than_six_samples_without_a_control_get_no_chart(self):
        labels = [f"fish {number}" for number in range(7)]
        result = compare([read_profile(self.reports["fish"], "genus", label) for label in labels])
        folder = write_comparison(self.root / "seven", result=result, reports=[self.reports["fish"]] * 7,
                                  sources=[{}] * 7, rank="genus", rank_label="Genus")
        self.assertFalse((folder / "krona.html").exists())
        self.assertIn("up to six samples", (folder / "report.html").read_text(encoding="utf-8"))
        self.assertIsNone(page_data(folder / "report.html")["tree"])
        self.assertFalse(json.loads((folder / "comparison.json").read_text(encoding="utf-8"))["chart"]["made"])

    def test_a_report_without_lineages_still_gets_its_table(self):
        plain = build_sample(self.root / "plain2", WATER, None, self.names)
        (plain / "ranks").mkdir()
        shutil.copy(self.reports["water"] / "ranks" / "genus.tsv", plain / "ranks" / "genus.tsv")
        result = compare([read_profile(self.reports["fish"], "genus", "fish")], [read_profile(plain, "genus", "w")])
        folder = write_comparison(self.root / "plain", result=result, reports=[self.reports["fish"], plain],
                                  sources=[{}, {}], rank="genus", rank_label="Genus")
        self.assertFalse((folder / "krona.html").exists())
        self.assertIn("The chart could not be made", (folder / "report.html").read_text(encoding="utf-8"))
        self.assertTrue((folder / "comparison_genus.tsv").is_file())

    def test_different_databases_and_pairs_are_said(self):
        paired = build_sample(self.root / "paired", WATER, self.nodes, self.names, paired=True)
        summary = json.loads((paired / "summary.json").read_text(encoding="utf-8"))
        summary["provenance"] = {"database": {"db_id": "viruses-2025", "manifest_sha256": "0" * 64},
                                 "profile": {"mode": "greedy"}}
        (paired / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
        result = compare([read_profile(self.reports["fish"], "genus", "fish")], [read_profile(paired, "genus", "w")])
        folder = write_comparison(self.root / "mixed", result=result, reports=[self.reports["fish"], paired],
                                  sources=[{}, {}], rank="genus", rank_label="Genus")
        record = json.loads((folder / "comparison.json").read_text(encoding="utf-8"))
        warnings = " ".join(record["warnings"])
        self.assertIn("different databases: ?, viruses-2025", warnings)
        self.assertIn("different search modes: ?, Greedy", warnings)
        self.assertIn("read pairs", warnings)
        self.assertEqual(page_data(folder / "krona.html")["unit"], "Reads or pairs")

    def test_different_search_settings_are_said(self):
        def sample(name, **profile):
            folder = build_sample(self.root / name, WATER, self.nodes, self.names)
            summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
            summary["provenance"] = {"profile": profile}
            (folder / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
            return folder

        def warnings(*reports, name):
            result = compare([read_profile(report, "genus", report.name) for report in reports])
            folder = write_comparison(self.root / name, result=result, reports=list(reports),
                                      sources=[{}] * len(reports), rank="genus", rank_label="Genus")
            record = json.loads((folder / "comparison.json").read_text(encoding="utf-8"))
            return [text for text in record["warnings"] if "search settings" in text], record["samples"]

        greedy = {"mode": "greedy", "min_length": 11, "min_score": 65, "mismatches": 3, "max_evalue": 0.01,
                  "seg_filter": True}
        first, second = sample("g1", **greedy, threads=4), sample("g2", **dict(greedy, max_evalue=1e-05), threads=8)
        said, samples = warnings(first, second, name="evalue")
        self.assertEqual(said, ["The samples were analysed with different search settings: Max. E-value: 1e-05 / 0.01."])
        self.assertEqual(samples[1]["search_settings"]["max_evalue"], 1e-05)
        self.assertEqual(warnings(first, sample("g3", **greedy, threads=16), name="threads")[0], [])
        # MEM asks for two of the settings; what a profile holds of the others changes none of its answers.
        mem = dict(greedy, mode="mem")
        m1, m2 = sample("m1", **mem), sample("m2", **dict(mem, min_length=20, seg_filter=False, min_score=80))
        said, samples = warnings(m1, m2, name="mem")
        self.assertEqual(said, ["The samples were analysed with different search settings: Min. length: 11 / 20; "
                                "SEG low-complexity filter: no / yes."])
        self.assertEqual(samples[0]["search_settings"], {"min_length": 11, "seg_filter": True})

    def test_the_report_speaks_the_window_language(self):
        folder = self.write(["fish"], ["water"], translate=lambda text: i18n.translate(text, "ru"), language="ru")
        text = (folder / "report.html").read_text(encoding="utf-8")
        self.assertIn('<html lang="ru">', text)
        self.assertIn("<title>Сравнение образцов</title>", text)
        data = page_data(folder / "krona.html")
        self.assertEqual((data["texts"]["By sample"], data["tree"]["name"][0]), ("По образцам", "Все прочтения"))
        self.assertEqual(data["percent"], "\u00a0%")
        shares = re.findall(r"<td class='num'>([\d,.]+)(.?%)</td>", text)
        self.assertEqual([sign for _, sign in shares], ["\u00a0%"] * 2)      # 80,0 %, as the window writes it
        self.assertTrue(all("," in share and "." not in share for share, _ in shares), shares)

    def test_the_comparisons_folder_is_inside_the_metapool_folder(self):
        self.assertEqual(comparisons_folder(Path("A:/MetaPool")), Path("A:/MetaPool/MetaPool-comparisons"))


class ScriptTests(unittest.TestCase):
    def test_every_text_of_the_script_is_translated_by_the_window(self):
        keys = {json.loads('"' + key + '"') for key in re.findall(r'\btr\("((?:[^"\\]|\\.)*)"', CHART_JS)}
        self.assertGreater(len(keys), 20)
        self.assertEqual(sorted(keys - set(TEXTS)), [])

    def node(self, check: str):
        """Run `check` (JavaScript printing one JSON value) with the chart's pure parts loaded under node."""
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder) / "chart.js"
            script.write_text(CHART_JS, encoding="utf-8")
            done = subprocess.run([node, "-e", "require(process.argv[1]); const t = globalThis.MetaPoolComparisonTest;"
                                   + check, str(script)], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_a_taxon_keeps_its_angle_in_every_view(self):
        """Three samples with only A and one control with only B gave A 75% «by
        sample» and 50% with the replicates combined. With controls each group now weighs half everywhere."""
        out = self.node(
            "const counts = [[10,10,10,10],[10,10,10,0],[0,0,0,10]], objects = [10,10,10,10];"
            "const series = [0,1,2,3].map(k => ({label: 's' + k, color: '#000', role_label: ''}));"
            "const groups = [{members: [0,1,2]}, {members: [3]}];"
            "const share = (list) => { const w = t.weightsOf(counts, objects, list); return [w[1] / w[0], w[2] / w[0]]; };"
            "console.log(JSON.stringify({each: share(t.perSample(series, groups)), groups: share(groups),"
            "  alone: share(t.perSample(series, null))}));")
        for view, expected in (("each", [0.5, 0.5]), ("groups", [0.5, 0.5]), ("alone", [0.75, 0.25])):
            for got, wanted in zip(out[view], expected):                # «alone»: no control, each sample weighs
                self.assertAlmostEqual(got, wanted, places=12, msg=view)  # the same

    def test_a_straight_label_stays_inside_its_ring(self):
        """A label was fitted against the arc's length, so on a whole ring it ran
        out of the chart."""
        out = self.node("console.log(JSON.stringify([t.straightRoom(100, 150, 2 * Math.PI), t.straightRoom(100, 150, 0.1),"
                        "  t.straightRoom(100, 150, Math.PI / 2)]));")
        whole, thin, quarter = out
        self.assertAlmostEqual(whole, 2 * math.sqrt(148 ** 2 - 125 ** 2))  # not the 785 px of the arc
        self.assertAlmostEqual(thin, 2 * 125 * math.sin(0.05))
        self.assertAlmostEqual(quarter, min(2 * math.sqrt(148 ** 2 - 125 ** 2), 2 * 125 * math.sin(math.pi / 4)))

    def test_a_taxon_of_one_group_is_not_coloured_towards_the_other(self):
        """10 of 5000 reads against none of 50: the half read added to the 50 weighed more than all the ten, and
        the chart had the taxon in the colour of the group that has none of it."""
        out = self.node("const r = (a, b, na, nb) => t.foldBin(Math.log2(t.foldRatio(a / na, b / nb,"
                        "  (a + 0.5) / na, (b + 0.5) / nb)));"
                        "console.log(JSON.stringify([r(10, 0, 5000, 50), r(0, 10, 50, 5000), r(400, 0, 1000, 1000),"
                        "  r(0, 400, 1000, 1000), r(40, 10, 1000, 1000), r(10, 10, 1000, 1000)]));")
        self.assertEqual(out, [3, 3, 6, 0, 4, 3])

    def test_the_pure_parts_under_node(self):
        out = self.node("const values = [-9,-3,-2.5,-2,-1.5,-1,-0.99,0,0.99,1,1.99,2,3,9];"
                        "const kids = [[1,2],[3,4],[],[],[]], w = [1, 0.6, 0.4, 0.5, 0.0005];"
                        "console.log(JSON.stringify({bins: values.map(t.foldBin), values: values,"
                        "  lay: t.layoutArcs(kids, w, 0, 7, 0.004), zoom: t.layoutArcs(kids, w, 1, 7, 0.004)}));")
        self.assertEqual(out["bins"], [fold_bin(value) for value in out["values"]])
        arcs = {arc["i"]: arc for arc in out["lay"]["arcs"]}
        self.assertEqual(sorted(arcs), [0, 1, 2, 3])                   # node 4 is too thin to draw
        self.assertAlmostEqual(arcs[0]["a1"] - arcs[0]["a0"], 2 * math.pi)
        self.assertAlmostEqual(arcs[1]["a1"] - arcs[1]["a0"], 0.6 * 2 * math.pi)
        self.assertAlmostEqual(arcs[2]["a0"], arcs[1]["a1"])          # siblings follow each other, largest first
        self.assertGreaterEqual(arcs[3]["a0"], arcs[1]["a0"])          # a child stays inside its parent
        self.assertLessEqual(arcs[3]["a1"], arcs[1]["a1"] + 1e-12)
        self.assertEqual([arc["rel"] for arc in out["lay"]["arcs"]], [0, 1, 2, 1])
        zoomed = {arc["i"]: arc for arc in out["zoom"]["arcs"]}
        self.assertAlmostEqual(zoomed[1]["a1"], 2 * math.pi)            # the focus is the whole circle
        self.assertAlmostEqual(zoomed[3]["a1"] - zoomed[3]["a0"], 0.5 / 0.6 * 2 * math.pi)


if __name__ == "__main__":
    unittest.main()
