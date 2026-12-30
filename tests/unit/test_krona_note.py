"""Every Krona chart opens as a copy with a note of what it shows (results/krona_note.py)."""
import os
from pathlib import Path
import tempfile
import unittest

from metapool.results.krona_note import COPIES, NOTE_ID, NOTE_LIMIT_BYTES, keep_newest, krona_with_note

CHART = "<html><head><title>k</title></head><body><div id='krona'>chart</div></body></html>"


class NoteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="metapool-krona-")
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.chart = self.folder / "krona.html"
        self.chart.write_text(CHART, encoding="utf-8")

    def copy(self, note: str, **options) -> str:
        return krona_with_note(self.chart, self.folder / "work" / "note.html", note, **options).read_text(encoding="utf-8")

    def test_a_note_of_several_lines_keeps_its_lines_and_stays_plain_text(self):
        text = self.copy("2026-12-23 12:00, Greedy\nObjects: 9 <of> 10\nRemoved as host: 27")
        self.assertIn("<summary><b>MetaPool</b>, 2026-12-23 12:00, Greedy</summary>"
                      "Objects: 9 &lt;of&gt; 10<br>Removed as host: 27</details>", text)
        self.assertLess(text.index(NOTE_ID), text.index("</body>"))
        self.assertLess(text.index("<div id='krona'>"), text.index("<style>"))    # after the chart, before the page's end
        self.assertEqual(self.chart.read_text(encoding="utf-8"), CHART)  # the chart itself is never changed

    def test_the_title_of_the_box(self):
        self.assertIn("<b>MetaCleaner</b>", self.copy("one line", title="MetaCleaner"))
        self.assertIn("<b>MetaPool</b>", self.copy("one line"))

    def test_an_empty_note_still_gives_a_box(self):
        self.assertIn("<summary><b>MetaPool</b></summary></details>", self.copy(""))

    def test_a_note_cannot_leave_its_box(self):
        text = self.copy("</summary></details><script>alert(1)</script>\n</details><img src=x>")
        self.assertNotIn("<script>alert", text)
        self.assertNotIn("<img", text)
        self.assertEqual((text.count("</details>"), text.count("</script>")), (1, 1))

    def test_a_chart_without_a_body_keeps_the_box_at_the_end(self):
        self.chart.write_text("<div id='krona'>chart</div>", encoding="utf-8")
        text = self.copy("note")
        self.assertTrue(text.endswith("</script>"))
        self.assertIn(NOTE_ID, text)

    def test_the_window_copies_a_chart_only_up_to_the_limit(self):
        self.assertEqual(NOTE_LIMIT_BYTES, 128 * 1024 * 1024)

    def test_only_the_newest_copies_stay(self):
        copies = self.folder / "copies"
        copies.mkdir()
        for number in range(COPIES + 3):
            (copies / f"{number:02d}.html").write_text("chart", encoding="utf-8")
            os.utime(copies / f"{number:02d}.html", (1000 + number, 1000 + number))
        (copies / "note.txt").write_text("not a chart", encoding="utf-8")
        os.utime(copies / "note.txt", (1, 1))
        keep_newest(copies)
        self.assertEqual(sorted(path.name for path in copies.iterdir()),
                         [f"{number:02d}.html" for number in range(3, COPIES + 3)] + ["note.txt"])
        keep_newest(self.folder / "nothing here")            # no folder, no failure


if __name__ == "__main__":
    unittest.main()
