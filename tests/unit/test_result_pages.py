"""The pages of the results look like the windows: one set of colours, one frame for a block, one way to write a percent."""
import json
from pathlib import Path
import re
import tempfile
import unittest

from metapool.genus import report as genus_report
from metapool.gui import i18n
from metapool.results import compare_chart, look, report


def used(text: str) -> set[str]:
    """The colours a page asks for: var(--name) in its style, hue("--name") in its script."""
    return set(re.findall(r"var\(--([a-z0-9-]+)\)", text)) | set(re.findall(r'hue\([^)]*?"--([a-z0-9]+)"', text))


def luminance(colour: str) -> float:
    parts = [int(colour[place:place + 2], 16) / 255 for place in (1, 3, 5)]
    return sum(weight * (part / 12.92 if part <= 0.03928 else ((part + 0.055) / 1.055) ** 2.4)
               for weight, part in zip((0.2126, 0.7152, 0.0722), parts))


def contrast(one: str, two: str) -> float:
    light, dark = sorted((luminance(one), luminance(two)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


class LookTests(unittest.TestCase):
    def test_the_colours_are_those_of_the_windows(self):
        try:
            from metapool.gui import theme
        except ImportError as error:        # a Linux without Tk
            self.skipTest(str(error))
        for name, colours in (("light", look.LIGHT), ("dark", look.DARK)):
            self.assertEqual(colours, {own: theme.THEMES[name][window] for own, window in look.NAMES.items()}, name)

    def test_every_colour_a_page_asks_for_is_there_in_both_looks(self):
        for name, style, script in (("MetaPool", report.STYLE, ""), ("comparison", compare_chart.STYLE, ""),
                                    ("MetaGenus", genus_report.STYLE, genus_report.SCRIPT)):
            with self.subTest(page=name):
                roots = re.findall(r":root\{(.*?)\}", style, re.S)
                said = [set(re.findall(r"--([a-z0-9-]+):", root)) for root in roots]
                light = set().union(*(names for names, root in zip(said, roots) if names))
                self.assertLessEqual(used(style + script), light)
                self.assertNotIn("\u00b7", style + script)
                self.assertNotRegex(style, r"border-radius:([4-9]|\d\d)")       # a tool for the desk, not cards of a web page
        dark = "".join(re.findall(r"@media \(prefers-color-scheme:dark\)\{:root\{(.*?)\}\}", genus_report.STYLE, re.S))
        self.assertEqual(set(re.findall(r"--([a-z0-9-]+):", dark)),
                         set(re.findall(r"--([a-z0-9-]+):", "".join(re.findall(r"(?<!\{):root\{(.*?)\}", genus_report.STYLE, re.S)))))

    def test_the_words_can_be_read(self):
        for colours in (look.LIGHT, look.DARK):
            for text, ground in (("ink", "page"), ("ink", "surface"), ("ink", "head"), ("ink", "stripe"), ("ink", "hover"), ("ink2", "page"),
                                 ("ink2", "surface"), ("ink2", "stripe"), ("accent", "surface"), ("accent", "chosen")):
                self.assertGreaterEqual(contrast(colours[text], colours[ground]), 4.5, (text, ground))


class ReportPageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def build(self, taxa: list[int], unclassified: int = 1, **options) -> str:
        """The page of a result with so many reads of each taxid 1000, 1001, …"""
        rows = [("C", 1000 + place) for place, count in enumerate(taxa) for _ in range(count)] + [("U", 0)] * unclassified
        (self.root / "reads.jsonl").write_text("".join(json.dumps({"id": f"r{number}", "ordinal": number, "header1": "x"}) + "\n"
                                                       for number in range(1, len(rows) + 1)), encoding="utf-8")
        (self.root / "answers.tsv").write_text("".join(f"{state}\tr{number}\t{taxid}" + ("\t70\n" if state == "C" else "\n")
                                                       for number, (state, taxid) in enumerate(rows, 1)), encoding="utf-8")
        made = report.build_report(self.root / "answers.tsv", self.root / "reads.jsonl", self.root / "report", profile_mode="greedy",
                                   paired=False, **options)
        page = (made / "report.html").read_text(encoding="utf-8")
        for path in re.findall(r'href="([^"]+)"', page):
            self.assertTrue((made / path).is_file(), path)
        self.assertNotIn("<script", page)
        return page

    def test_the_numbers_the_sample_and_the_longest_bar(self):
        page = self.build([1200, 300, 1], unclassified=499, provenance={
            "batch_sample": {"number": 1, "label": "hive <A>"}, "database": {"db_id": "viruses"}, "engine": {"version": "1.10.3"}})
        self.assertIn("<h1>hive &lt;A&gt;</h1>", page)
        self.assertIn("<title>hive &lt;A&gt; — MetaPool</title>", page)
        self.assertIn("MetaPool result: Greedy, database viruses, Kaiju 1.10.3</p>", page)
        self.assertEqual(re.findall(r"<div><b>(.*?)</b>(.*?)</div>", page), [
            ("2,000", "Reads"), ("1,501", "Classified"), ("499", "Unclassified"), ("75.0%", "Share classified"), ("3", "Taxa")])
        self.assertEqual(re.findall(r"width:(\d+)%", page.partition("<tbody>")[2]), ["100", "25", "1"])     # a taxon of one read has a bar too
        self.assertIn("<td class='n'>60.000%</td><td class='n'>1,200</td>", page)
        self.assertNotIn("Here are the first", page)

    def test_more_taxa_than_the_page_shows_is_said(self):
        page = self.build([1] * 203)
        self.assertEqual(page.count("<td class='share'>"), report.SHOWN_TAXA)
        self.assertIn("Here are the first 200 of 203.", page)
        self.assertIn("<h1>All reads</h1>", page)

    def test_a_result_without_a_classified_read(self):
        page = self.build([], unclassified=3)
        self.assertIn("<div><b>0.0%</b>Share classified</div>", page)
        self.assertEqual(page.count("<td"), 0)


class PercentTests(unittest.TestCase):
    def test_no_text_has_a_percent_sign_after_a_number_of_its_own(self):
        """The language says whether a space stands before it (i18n.percent); of a worker's text the sign is a part."""
        for code in i18n.LANGUAGES:
            window, _ = i18n.locale(code)
            for key, value in window.items():
                for text in (key, value):
                    self.assertNotRegex(text, r"\}[ \u00a0\u202f]?%", (code, key))


if __name__ == "__main__":
    unittest.main()
