"""Samples against control samples (fish against water): results/compare.py and its dialog.

Samples without a control, each sample's share and the difference in the table, the «not
significant» categories, and the dialog writing a comparison folder (test_compare_report.py)."""
import json
import math
from pathlib import Path
import tempfile
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

import no_boxes  # noqa: F401  (a message box nobody expects fails the test)
from metapool.results.compare import bh_q, compare, distinct_labels, read_profile, welch_p, write_table

HEADER = "taxid\tscientific_name\tobjects\tpercent_all_objects\ttaxon_path\n"


def write_report(report: Path, rank: str, taxa: dict[str, int], unclassified: int, viruses: int = 0, objects: int | None = None) -> Path:
    """ranks/<rank>.tsv as report.py writes it: taxa, then Viruses, «cannot be assigned», unclassified; and summary.json."""
    (report / "ranks").mkdir(parents=True, exist_ok=True)
    total = sum(taxa.values()) + unclassified + viruses if objects is None else objects
    (report / "summary.json").write_text(json.dumps({"objects": total}), encoding="utf-8")
    lines = [HEADER] + [f"{taxid}\tTaxon {taxid}\t{count}\t{count * 100 / total:.8f}\tBacteria;Taxon {taxid}\n"
                        for taxid, count in taxa.items()]
    lines += [f"10239\tViruses\t{viruses}\t{viruses * 100 / total:.8f}\t\n", f"NA\tcannot be assigned to a (non-viral) {rank}\t0\t0.0\t\n",
              f"NA\tunclassified\t{unclassified}\t{unclassified * 100 / total:.8f}\t\n"]
    (report / "ranks" / f"{rank}.tsv").write_text("".join(lines), encoding="utf-8")
    return report


class CompareTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def profile(self, name, taxa, unclassified=0):
        return read_profile(write_report(self.root / name, "genus", taxa, unclassified), "genus", name)

    def test_a_profile_counts_every_read_and_only_real_taxa(self):
        profile = self.profile("fish", {"1": 30, "2": 20}, unclassified=50)
        self.assertEqual(profile.total, 100)
        self.assertEqual(sorted(profile.taxa), ["1", "2"])  # not Viruses with 0, not the NA rows

    def test_a_rank_inside_the_same_rank_does_not_make_more_reads(self):
        """In a taxonomy of one's own the 40 reads of genus 2, which lies inside genus 1, are in the rows of both."""
        fish = read_profile(write_report(self.root / "fish", "genus", {"1": 70, "2": 40}, 30, objects=100), "genus", "fish")
        self.assertEqual(fish.total, 100)
        rows = {row["taxid"]: row["shares"] for row in compare([fish, self.profile("bird", {"1": 100})])["rows"]}
        self.assertEqual(rows, {"1": [70.0, 100.0], "2": [40.0, 0.0]})
        with self.assertRaisesRegex(ValueError, "does not have every read"):        # a table that was cut short
            read_profile(write_report(self.root / "cut", "genus", {"1": 70}, 20, objects=100), "genus", "cut")

    def test_viruses_are_compared_as_one_taxon(self):
        """The Viruses row has no lineage; left out, phages would never show."""
        water = read_profile(write_report(self.root / "water", "genus", {"1": 30}, unclassified=50, viruses=20), "genus", "water")
        self.assertEqual(water.total, 100)
        self.assertEqual(water.taxa["10239"], ("Viruses", 20, "Viruses"))
        fish = self.profile("fish", {"1": 30}, unclassified=70)
        rows = {row["taxid"]: row for row in compare([fish], [water], min_reads=1)["rows"]}
        self.assertEqual(rows["10239"]["category"], "only_control")
        self.assertAlmostEqual(rows["10239"]["control_share"], 20.0)

    def test_one_pair_gives_ratios_and_categories_without_a_test(self):
        fish = self.profile("fish", {"1": 400, "2": 100, "3": 50, "4": 2}, unclassified=448)   # 1000 reads
        water = self.profile("water", {"1": 100, "2": 100, "5": 300}, unclassified=500)         # 1000 reads
        result = compare([fish], [water], fold=2.0, min_reads=10)
        by = {row["taxid"]: row for row in result["rows"]}
        self.assertFalse(result["tested"])
        self.assertEqual(by["1"]["category"], "enriched")       # 40% vs 10%
        self.assertAlmostEqual(by["1"]["ratio"], 4.0)
        self.assertEqual(by["2"]["category"], "similar")        # 10% vs 10%
        self.assertEqual(by["3"]["category"], "only_sample")
        self.assertTrue(math.isinf(by["3"]["ratio"]))
        self.assertEqual(by["4"]["category"], "few_reads")
        self.assertEqual(by["5"]["category"], "only_control")
        self.assertIsNone(by["1"]["q"])
        self.assertEqual([row["category"] for row in result["rows"]][:2], ["only_sample", "enriched"])

    def test_exactly_as_many_times_as_asked_is_a_difference(self):
        """1 and 7 of 1000 against 2 of 1000 are twice as many, and come out as 1.9999999999999998."""
        few, many = (self.profile(f"few{n}", {"1": n}, unclassified=1000 - n) for n in (1, 7))
        two = self.profile("two", {"1": 2}, unclassified=998)
        up = compare([few, many], [two], fold=2.0, min_reads=10)["rows"][0]
        self.assertLess(up["ratio"], 2.0)                             # the case the edge is for
        self.assertEqual(up["category"], "enriched")
        self.assertEqual(compare([two], [few, many], fold=2.0, min_reads=10)["rows"][0]["category"], "depleted")
        less = self.profile("less", {"1": 1999}, unclassified=998001)
        one = self.profile("one", {"1": 1000}, unclassified=999000)
        self.assertEqual(compare([less], [one], fold=2.0, min_reads=10)["rows"][0]["category"], "similar")

    def test_replicates_need_a_significant_difference(self):
        fish = [self.profile(f"fish{i}", {"1": n, "2": m}, unclassified=1000 - n - m)
                for i, (n, m) in enumerate(((400, 30), (420, 300), (390, 5)))]
        water = [self.profile(f"water{i}", {"1": n, "2": m}, unclassified=1000 - n - m)
                 for i, (n, m) in enumerate(((100, 10), (110, 100), (95, 4)))]
        result = compare(fish, water, fold=2.0, min_reads=10)
        by = {row["taxid"]: row for row in result["rows"]}
        self.assertTrue(result["tested"])
        self.assertEqual(by["1"]["category"], "enriched")          # steady 4x: significant
        self.assertLess(by["1"]["q"], 0.05)
        # 3x on average, but noisy: not significant, which is not «similar»: the difference is said.
        self.assertEqual(by["2"]["category"], "enriched_ns")
        self.assertGreater(by["2"]["q"], 0.05)
        self.assertEqual(result["counts"]["enriched_ns"], 1)

    def test_a_large_difference_that_is_not_significant_is_not_called_similar(self):
        """Two fish and two waters; 19x more in the water, but two replicates give no significance."""
        fish = [self.profile(f"fish{i}", {"7": n}, unclassified=1000 - n) for i, n in enumerate((5, 10))]
        water = [self.profile(f"water{i}", {"7": n}, unclassified=1000 - n) for i, n in enumerate((140, 144))]
        row = compare(fish, water)["rows"][0]
        self.assertGreater(row["q"], 0.05)
        self.assertEqual(row["category"], "depleted_ns")
        self.assertAlmostEqual(row["difference"], 0.75 - 14.2)
        self.assertAlmostEqual(row["shares"][2], 14.0)

    def test_samples_without_a_control_get_their_shares_only(self):
        a = self.profile("a", {"1": 50, "2": 10}, unclassified=40)
        b = self.profile("b", {"1": 10, "3": 30}, unclassified=60)
        c = self.profile("c", {"1": 30}, unclassified=70)
        result = compare([a, b, c])
        self.assertFalse(result["controlled"])
        self.assertEqual(result["labels"], ["a", "b", "c"])
        self.assertEqual([row["taxid"] for row in result["rows"]], ["1", "3", "2"])     # spread 40, 30, 10
        self.assertEqual({row["category"] for row in result["rows"]}, {None})
        self.assertEqual(result["rows"][0]["shares"], [50.0, 10.0, 30.0])
        text = write_table(result, self.root / "three.tsv").read_text(encoding="utf-8")
        self.assertIn("# controls: none", text)
        self.assertIn("none (no control)", text)
        header = next(line for line in text.splitlines() if not line.startswith("#")).split("\t")
        self.assertEqual(header[-6:], ["a", "b", "c", "a %", "b %", "c %"])
        self.assertIn("\t1\tTaxon 1\t30.000000\t\t\t90\t\t\t\t", text)
        with self.assertRaises(ValueError):
            compare([a])                                           # one sample alone compares with nothing

    def test_equal_labels_get_their_own_columns(self):
        one, two = self.profile("x", {"1": 5}, unclassified=5), self.profile("y", {"1": 6}, unclassified=4)
        one.label = two.label = "fish"
        self.assertEqual(compare([one, two])["labels"], ["fish", "fish (2)"])
        # a made-up name must not take another sample's own label.
        self.assertEqual(distinct_labels(["fish", "fish", "fish (2)"]), ["fish", "fish (3)", "fish (2)"])
        self.assertEqual(distinct_labels(["a", "a (2)", "a", " a "]), ["a", "a (2)", "a (3)", "a (4)"])

    def test_settings_that_are_not_finite_are_refused(self):
        """«nan» and «inf» typed as the fold passed and made comparison.json invalid."""
        fish = self.profile("fish", {"1": 40}, unclassified=60)
        water = self.profile("water", {"1": 10}, unclassified=90)
        for fold in (math.nan, math.inf, -math.inf):
            with self.assertRaises(ValueError):
                compare([fish], [water], fold=fold)
        with self.assertRaises(ValueError):
            compare([fish], [water], alpha=math.nan)

    def test_welch_and_bh_match_known_values(self):
        self.assertAlmostEqual(welch_p([1, 2, 3, 4, 5], [2, 4, 6, 8, 10]), 0.10753119, places=6)  # SciPy
        self.assertIsNone(welch_p([1], [1, 2]))
        self.assertEqual(bh_q([0.01, 0.04, None, 0.03, 0.5]), [0.04, 0.04 * 4 / 3, None, 0.04 * 4 / 3, 0.5])

    def test_the_table_has_its_settings_and_every_row(self):
        fish = self.profile("fish", {"1": 40, "3": 20}, unclassified=40)
        water = self.profile("water", {"1": 10}, unclassified=90)
        result = compare([fish], [water])
        text = write_table(result, self.root / "comparison.tsv").read_text(encoding="utf-8")
        self.assertIn("# samples: fish", text)
        self.assertIn("none (one sample or one control)", text)
        self.assertIn("only_sample\t3\tTaxon 3\t20.000000\t0.000000\tinf", text)
        self.assertEqual(len([line for line in text.splitlines() if not line.startswith("#")]), 3)

    def test_wrong_input_is_refused(self):
        fish = self.profile("fish", {"1": 40}, unclassified=60)
        with self.assertRaises(ValueError):
            compare([fish], [])
        with self.assertRaises(ValueError):
            compare([fish], [fish], fold=1.0)


class DialogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="MetaPool сравнение ")
        self.root_dir = Path(self.temp.name)
        try:
            self.tk_root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display unavailable: {error}")
        self.tk_root.withdraw()

    def tearDown(self):
        try:
            self.tk_root.destroy()
        except tk.TclError:
            pass
        self.temp.cleanup()

    def app_with_analyses(self):
        """The window with three finished analyses (fish, water, a second fish; real reports) and a failed one."""
        from metapool.gui.app import MetaPoolApp
        from metapool.runtime.jobs import JobController
        from test_compare_report import FISH, FISH2, WATER, build_sample, write_taxonomy
        app = MetaPoolApp(self.tk_root, self.root_dir / "project", controller=JobController(self.root_dir / "jobs"),
                          language="ru")
        app._closing = True
        nodes, names = write_taxonomy(self.root_dir)
        history = {}
        for run_id, sample in (("20261122-100000-aaaa", FISH), ("20261122-110000-bbbb", WATER),
                               ("20261122-130000-dddd", FISH2)):
            results = self.root_dir / run_id / "results"
            build_sample(results, sample, nodes, names)
            history[run_id] = {"run_id": run_id, "state": "completed", "result_path": str(results / "classification.tsv"),
                               "spec": {"input1": f"C:/reads/{run_id}.fq", "extra_samples": [], "sample_labels": []}}
        history["20261122-120000-cccc"] = {"run_id": "20261122-120000-cccc", "state": "failed", "spec": {}}
        app._history = history
        app._compare_dialog()
        form = app._comparison_form
        labels = [form["pick"].set(row, "label") for row in form["pick"].get_children()]
        rows = {key: next(str(i) for i, label in enumerate(labels) if key in label) for key in ("aaaa", "bbbb", "dddd")}
        return app, form, rows

    def run_form(self, app, form, roles):
        form["roles"].clear()
        form["roles"].update(roles)
        with patch.object(app, "_background", side_effect=lambda action, kind, **_: app._handle_event(kind, action())):
            form["run"]()

    def test_fish_against_water_from_two_finished_analyses(self):
        app, form, rows = self.app_with_analyses()
        self.assertEqual(len(form["rows"]), 3)  # the failed analysis is not offered
        form["roles"].update({rows["aaaa"]: "sample", rows["bbbb"]: "control"})
        form["paint"]()
        self.assertTrue(form["pick"].item(rows["aaaa"], "image"))          # the colour squares of the chart
        self.assertTrue(form["pick"].item(rows["bbbb"], "image"))
        self.assertFalse(form["pick"].item(rows["dddd"], "image"))
        self.run_form(app, form, {rows["aaaa"]: "sample", rows["bbbb"]: "control"})
        data = form["data"]
        self.assertEqual({row["taxid"]: row["category"] for row in data["rows"]},
                         {"642": "enriched", "237": "enriched", "44013": "depleted", "10239": "depleted",
                          "1129": "only_control"})
        self.assertEqual(len(form["result"].get_children()), 5)
        note = form["note"].get()
        self.assertIn("без проверки значимости", note)
        self.assertIn("Сравнение сохранено", note)
        folder = Path(form["folder"])
        self.assertEqual(folder.parent, (self.root_dir / "project" / "MetaPool-comparisons").resolve())
        self.assertTrue((folder / "report.html").is_file() and (folder / "krona.html").is_file())
        self.assertIn('lang="ru"', (folder / "report.html").read_text(encoding="utf-8"))
        for button in ("krona_button", "report_button", "folder_button"):
            self.assertFalse(form[button].instate(["disabled"]), button)
        with patch("metapool.gui.app.open_path") as opened:
            form["open"]("report.html")
        self.assertEqual(Path(opened.call_args[0][0]).name, "report.html")
        target = self.root_dir / "fish_vs_water.tsv"
        with patch("metapool.gui.app.filedialog.asksaveasfilename", return_value=str(target)):
            form["save"]()
        self.assertTrue(target.read_text(encoding="utf-8").startswith("# samples:"))
        app._sort_comparison(form, "difference")                          # a click on a heading sorts
        first = form["result"].item(form["result"].get_children()[0], "values")
        self.assertEqual(first[1], "Aeromonas")                            # +38.5 pp, the largest difference

    def test_differences_only_and_samples_without_a_control(self):
        app, form, rows = self.app_with_analyses()
        self.run_form(app, form, {rows["aaaa"]: "sample", rows["dddd"]: "control"})   # two fish: nothing differs
        self.assertEqual({row["category"] for row in form["data"]["rows"]}, {"similar", "few_reads"})
        self.assertEqual(len(form["result"].get_children()), 5)
        form["show"].set("Только различия")                               # «Differences only» in Russian
        form["fill"]()
        self.assertEqual(form["result"].get_children(), ())
        self.run_form(app, form, {rows["aaaa"]: "sample", rows["bbbb"]: "sample", rows["dddd"]: "sample"})
        data = form["data"]
        self.assertFalse(data["controlled"])
        self.assertEqual(len(form["result"]["columns"]), 5)               # taxon, three samples, spread
        self.assertIn("Контроль не отмечен", form["note"].get())
        self.assertFalse(form["krona_button"].instate(["disabled"]))

    def test_while_something_runs_in_the_main_window_it_says_so_and_does_not_wait_for_ever(self):
        """«Comparing…» stood in the dialog though nothing had begun."""
        app, form, rows = self.app_with_analyses()
        form["roles"].update({rows["aaaa"]: "sample", rows["bbbb"]: "control"})
        app._worker = Mock(is_alive=lambda: True)
        form["run"]()
        self.assertEqual(form["note"].get(), "Дождитесь окончания текущего действия.")
        self.assertFalse(form["pending"])
        app._worker = None
        self.run_form(app, form, {rows["aaaa"]: "sample", rows["bbbb"]: "control"})
        self.assertIsNotNone(form["data"])

    def test_a_second_dialog_is_the_first_one(self):
        """An answer went to the dialog that was opened last, whichever had asked."""
        app, form, _ = self.app_with_analyses()
        app._compare_dialog()
        self.assertIs(app._comparison_form, form)
        form["dialog"].destroy()
        app._compare_dialog()
        self.assertIsNot(app._comparison_form, form)
        app._comparison_form["dialog"].destroy()

    def test_one_sample_alone_is_refused(self):
        app, form, rows = self.app_with_analyses()
        with patch("metapool.gui.app.messagebox.showinfo") as told:
            self.run_form(app, form, {rows["aaaa"]: "sample"})
        self.assertIn("хотя бы два образца", told.call_args[0][1])
        self.assertIsNone(form["data"])


if __name__ == "__main__":
    unittest.main()
