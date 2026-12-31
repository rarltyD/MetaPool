"""run_itsx.py of the ITSx package: what it asks ITSx, what it takes for an answer, and that a part of the answers is never left for the whole."""
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("run_itsx_test", ROOT / "native/itsx/run_itsx.py")
run_itsx = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(run_itsx)
Failed, Killed = run_itsx.Failed, run_itsx.Killed

BEFORE, BEHIND = "GGATCATTA", "CAACGGATC"     # the ends of the two genes in these tests
MODELS = "".join(f"HMMER3/f\nNAME  {name}\nLENG  45\n//\n" for name in ("1_SSU_end_a", "1_SSU_end_b", "2_5.8S_start", "3_End_5.8S", "4_LSU_start"))


def in_folder(test) -> Path:
    kept = tempfile.TemporaryDirectory()
    test.addCleanup(kept.cleanup)
    return Path(kept.name)


class ScriptTests(unittest.TestCase):
    def test_it_is_plain_ascii(self):
        """The builder of the package reads it as such; another letter was found only there."""
        self.assertTrue((ROOT / "native/itsx/run_itsx.py").read_text(encoding="utf-8").isascii())


class TableTests(unittest.TestCase):
    """Lines of ITSx's own tables: which of these sequences it writes out, and from where to where."""

    def check(self, region, cases):
        text = "".join(f"q{number}\t{line}\n" for number, (line, _) in enumerate(cases))
        self.assertEqual(run_itsx.places(text, region), {f"q{number}": where for number, (_, where) in enumerate(cases) if where})

    def test_its1(self):
        self.check("ITS1", (
            ("671 bp.\tSSU: 1-68\tITS1: 69-246\t5.8S: No end\tITS2: Not found\tLSU: Not found\tBroken or partial sequence, only partial 5.8S! ", (69, 246)),
            ("682 bp.\tSSU: 1-124\tITS1: 125-272\t5.8S: 273-430\tITS2: 431-622\tLSU: 623-682\t", (125, 272)),
            ("590 bp.\tSSU: 1-96\tITS1: 97-590\t5.8S: Not found\tITS2: Not found\tLSU: Not found\tBroken or partial sequence, no 5.8S! ", None),
            ("585 bp.\tSSU: Not found\tITS1: 1-178\t5.8S: No end\tITS2: Not found\tLSU: Not found\tBroken or partial sequence, only partial 5.8S! ", None),
            ("626 bp.\tSSU: 1-68\tITS1: 69-444\t5.8S: No start\tITS2: 272-444\tLSU: 445-626\tBroken or partial sequence, only partial 5.8S! ", None),
            ("697 bp.\tSSU: 1-556\tITS1: 557-557\t5.8S: Overlap SSU\tITS2: Not found\tLSU: Not found\tBroken or partial sequence, only partial 5.8S! "
             "5.8S seem to overlap with SSU! Chimeric! ", None)))

    def test_its2(self):
        self.check("ITS2", (
            ("572 bp.\tSSU: Not found\tITS1: Not found\t5.8S: No start\tITS2: 310-460\tLSU: 461-572\tBroken or partial sequence, only partial 5.8S! ", (310, 460)),
            ("268 bp.\tSSU: Not found\tITS1: Not found\t5.8S: Not found\tITS2: 1-208\tLSU: 209-268\tBroken or partial sequence, no 5.8S! ", None),
            ("610 bp.\tSSU: Not found\tITS1: Not found\t5.8S: No start\tITS2: 418-610\tLSU: Not found\tBroken or partial sequence, only partial 5.8S! ", None),
            ("649 bp.\tSSU: 1-68\tITS1: 69-225\t5.8S: No end\tITS2: 270-589\tLSU: 590-649\tBroken or partial sequence, only partial 5.8S! ", None),
            ("604 bp.\tSSU: Not found\tITS1: Not found\t5.8S: No start\tITS2: 0-0\tLSU: 36-604\tBroken or partial sequence, only partial 5.8S! "
             "5.8S seem to overlap with LSU! Chimeric! ", None)))

    def test_the_whole_its(self):
        self.check("ITS", (
            ("682 bp.\tSSU: 1-124\tITS1: 125-272\t5.8S: 273-430\tITS2: 431-622\tLSU: 623-682\t", (125, 622)),
            ("626 bp.\tSSU: 1-68\tITS1: 69-444\t5.8S: No start\tITS2: 272-444\tLSU: 445-626\tBroken or partial sequence, only partial 5.8S! ", (69, 444)),
            ("649 bp.\tSSU: 1-68\tITS1: 69-225\t5.8S: No end\tITS2: 270-589\tLSU: 590-649\tBroken or partial sequence, only partial 5.8S! ", (69, 589)),
            ("695 bp.\tSSU: 1-419\tITS1: 420-586\t5.8S: 587-49\tITS2: 50-225\tLSU: 226-695\tChimeric! ", None),
            ("778 bp.\tSSU: Not found\tITS1: 1-204\t5.8S: 205-362\tITS2: 363-718\tLSU: 719-778\t", None),
            ("570 bp.\tSSU: 1-68\tITS1: 69-215\t5.8S: 216-373\tITS2: 374-570\tLSU: Not found\t", None)))


class AnswerTests(unittest.TestCase):
    """What one run of ITSx leaves, and what is taken for an answer."""
    SEQUENCES = [f"TT{BEFORE}ACGTACGTAC{BEHIND}G", "ACGT" * 9, f"{BEFORE}TTTTCCCC{BEHIND}"]
    ROWS = ["q0\t31 bp.\tSSU: 1-11\tITS1: 12-21\t5.8S: No end\tITS2: Not found\tLSU: Not found\t",
            "q2\t26 bp.\tSSU: 1-9\tITS1: 10-17\t5.8S: No end\tITS2: Not found\tLSU: Not found\t"]
    REGIONS = [("q0", "ACGTACGTAC"), ("q2", "ttttcccc")]

    def ask(self, rows=None, regions=None, *, read=3, code=0, said="", sequences=None, region="ITS1"):
        def itsx(argv, cwd, **_):
            for name, text in (("x.summary.txt", f"ITSx run started.\nNumber of sequences in input file:       \t{read}\n"),
                               ("x.positions.txt", "".join(row + "\n" for row in (self.ROWS if rows is None else rows))),
                               (f"x.{run_itsx.REGIONS[region][1]}.fasta", "".join(f">{name}\n{letters}\n" for name, letters in (self.REGIONS if regions is None else regions)))):
                (cwd / name).write_text(text, encoding="ascii")
            return subprocess.CompletedProcess(argv, code, "", said)
        folder = in_folder(self) / "part0"
        with mock.patch.object(run_itsx.subprocess, "run", itsx), mock.patch.object(run_itsx.os, "symlink"), mock.patch.object(run_itsx, "room_for"):
            try:
                return run_itsx.ask(folder, Path("models"), sequences or self.SEQUENCES, region)
            finally:
                self.left = folder.exists()

    def test_the_region_of_every_sequence(self):
        self.assertEqual(self.ask(), [(11, 21), None, (9, 17)])
        self.assertFalse(self.left)

    def test_the_file_of_the_whole_its_has_a_letter_more(self):
        letters = f"{BEFORE}TTTTCCCC{BEHIND}"
        row = "q0\t26 bp.\tSSU: 1-9\tITS1: Not found\t5.8S: Not found\tITS2: Not found\tLSU: 18-26\t"
        self.assertEqual(self.ask([row], [("q0", "TTTTCCCCC")], read=1, sequences=[letters], region="ITS"), [(9, 17)])

    def test_an_answer_that_is_not_whole_is_refused(self):
        beyond = [self.ROWS[0], self.ROWS[1].replace("ITS1: 10-17", "ITS1: 10-27")]
        for what, said, more in (
                ("a region is missing", "did not write out every region of its table: q2 of part0 is missing", {"regions": self.REGIONS[:1]}),
                ("none is there", "q0 of part0 is missing", {"regions": []}),
                ("one comes twice", "do not agree: q0 of part0", {"regions": [*self.REGIONS, self.REGIONS[0]]}),
                ("one that is not in the table", "do not agree: q1 of part0", {"regions": [*self.REGIONS, ("q1", "ACGT")]}),
                ("other letters", "do not agree: q0 of part0", {"regions": [("q0", "ACGTACGTAG"), self.REGIONS[1]]}),
                ("cut short", "do not agree: q2 of part0", {"regions": [self.REGIONS[0], ("q2", "ttttccc")]}),
                ("an end behind the sequence", "do not agree: q2 of part0", {"rows": beyond, "regions": [self.REGIONS[0], ("q2", f"TTTTCCCC{BEHIND}")]}),
                ("fewer were read", "ITSx read 2 of 3 sequences", {"read": 2}),
                ("it failed", "ITSx failed (exit code 1): a FATAL ERROR", {"code": 1, "said": "a FATAL ERROR\n"})):
            with self.subTest(what), self.assertRaises(Failed) as refused:
                self.ask(**more)
            self.assertIn(said, str(refused.exception))
            self.assertNotIsInstance(refused.exception, Killed)

    def test_linux_ended_it(self):
        for code, said in ((137, ""), (1, "hmmsearch was killed\nitsx: ITSx did not finish")):
            with self.subTest(code=code), self.assertRaises(Killed):
                self.ask(code=code, said=said)


class CutTests(unittest.TestCase):
    def setUp(self):
        self.folder, self.asked = in_folder(self), []
        models = self.folder / "package/itsx/models"
        models.mkdir(parents=True)
        (models / "F.hmm").write_text(MODELS, encoding="ascii", newline="\n")
        for name, other in (("HERE", self.folder / "package"), ("room_for", lambda *_: None), ("ask", self.ask)):
            patched = mock.patch.object(run_itsx, name, other)
            patched.start()
            self.addCleanup(patched.stop)
        self.source, self.target = self.folder / "reads.fa", self.folder / "regions.fa"

    def ask(self, folder, models, sequences, region):
        self.asked.append(list(sequences))
        found = []
        for letters in sequences:
            start, end = letters.find(BEFORE), letters.find(BEHIND)
            found.append((start + len(BEFORE), end) if start >= 0 and end >= 0 else None)
        return found

    def cut(self, reads, **more):
        self.source.write_text("".join(f">{name}\n{letters}\n" for name, letters in reads), encoding="ascii", newline="\n")
        return run_itsx.cut(self.source, self.target, "ITS1", more.pop("forward", ""), more.pop("reverse", ""), **more)

    def test_one_question_for_equal_sequences_and_an_answer_for_each(self):
        region = "ACGTTGCA" * 5
        reads = [("a;sample=s1;size=3", f"TT{BEFORE}{region}{BEHIND}"), ("b;sample=s2;size=2", "ACGT" * 20), ("c;sample=s2;size=1", f"tt{BEFORE}{region}{BEHIND}".lower()),
                 ("d;sample=s1;size=9", f"{BEFORE}{region[:31]}{BEHIND}"), ("e;sample=s3;size=4", f"{BEFORE}{region[:32]}{BEHIND}AC")]
        for threads, part in ((1, 2000), (3, 1), (2, 2)):
            with self.subTest(threads=threads, part=part):
                self.asked = []
                counts = self.cut(reads, threads=threads, part=part)
                self.assertEqual(counts, {"sequences": 5, "different": 4, "asked": 4, "found": 4, "short": 1})
                self.assertEqual(self.target.read_text(encoding="ascii"), f">a;sample=s1;size=3\n{region}\n>c;sample=s2;size=1\n{region}\n>e;sample=s3;size=4\n{region[:32]}\n")
                self.assertEqual(sorted(letters for asked in self.asked for letters in asked), sorted({letters.upper() for _, letters in reads}))
                self.assertLessEqual(max(map(len, self.asked)), part)
                self.target.unlink()
        self.assertEqual(sorted(path.name for path in self.folder.iterdir()), ["package", "reads.fa"])

    def test_the_primers_stand_in_the_question_and_not_in_the_answer(self):
        region = "ACGTTGCA" * 5
        # the reverse primer, turned, is the end of what lies behind the region; the ends of the genes are begun by the primers here
        reads = [("a", BEFORE[4:] + region + BEHIND[:5]), ("b", region)]
        self.cut(reads, forward="TT" + BEFORE[:4], reverse="GATC")
        self.assertEqual(self.asked, [["TT" + BEFORE[:4] + letters + "GATC" for _, letters in reads]])
        self.assertEqual(self.target.read_text(encoding="ascii"), f">a\n{region}\n")
        self.target.unlink()
        with mock.patch.object(run_itsx, "ask", lambda folder, models, sequences, region: [(2, len(letters) - 1) for letters in sequences]):
            self.cut(reads[1:], forward="TT" + BEFORE[:4], reverse="GATC")      # a region that ITSx sees in the primers themselves
        self.assertEqual(self.target.read_text(encoding="ascii"), f">b\n{region}\n")

    def test_a_rare_sequence_is_cut_where_a_frequent_one_has_the_ends_of_the_genes(self):
        """ITSx is asked for the frequent ones first, whatever the order of the file, and for a rare one only when its pieces of the genes are others."""
        before, behind, one, other = "TTGCAGGA" + BEFORE, BEHIND + "TCTTGGTTC", "ACGTTGCA" * 5, "GGCCTTAACC" * 4
        wrong = "TAGCCGGA" + BEFORE                 # two letters of the gene are others
        rare = {"the same ends": f"{before}{other}{behind}", "two letters wrong": f"{wrong}{other}{behind}", "at the other end": f"{before}{other}{BEHIND}TCATGCTTC"}
        asked = {"three letters wrong": f"TAGCCGCA{BEFORE}{other}{behind}", "one next to the region": f"{before[:-1]}T{other}{behind}", "a letter less": f"{before[1:]}{other}{behind}",
                 "nothing between them": before + behind, "no gene behind": before + other}
        reads = [(f"r{number};sample=s1;size=1", letters) for number, letters in enumerate([*rare.values(), *asked.values()])]
        reads += [("f;sample=s1;size=5", f"{before}{one}{behind}"), ("g;sample=s2;size=3", f"{before}{one}{behind}".lower())]    # together they are frequent
        told = f">r0;sample=s1;size=1\n{other}\n>r1;sample=s1;size=1\n{other}\n>r2;sample=s1;size=1\n{other}\n>r3;sample=s1;size=1\n{other}\n>r5;sample=s1;size=1\n{other}\n"
        for threads, part in ((1, 2000), (3, 1)):
            with self.subTest(threads=threads, part=part):
                self.asked = []
                counts = self.cut(reads, threads=threads, part=part)
                self.assertEqual(self.asked[0], [reads[-2][1]])
                self.assertEqual(sorted(letters for one in self.asked[1:] for letters in one), sorted(asked.values()))
                self.assertEqual(counts, {"sequences": 10, "different": 9, "asked": 6, "found": 8, "short": 1})
                self.assertEqual(self.target.read_text(encoding="ascii"), f"{told}>f;sample=s1;size=5\n{one}\n>g;sample=s2;size=3\n{one}\n")
                self.target.unlink()
        self.asked = []
        self.cut(reads, frequent=1)                 # ITSx for all of them
        self.assertEqual((sum(map(len, self.asked)), self.target.read_text(encoding="ascii")), (9, f"{told}>f;sample=s1;size=5\n{one}\n>g;sample=s2;size=3\n{one}\n"))

    def test_the_piece_of_a_gene_that_is_most_alike(self):
        known = {"ACGTACGTACGTAA": 5, "ACGTACGTACGTA": 9, "TCGTACGTACGTAA": 30, "ACGT": 1000, "": 7}
        gene = run_itsx.Gene(known)
        self.assertEqual(gene.known, ["TCGTACGTACGTAA", "ACGTACGTACGTA", "ACGTACGTACGTAA"])         # by their reads; those of a few letters say nothing
        for letters, length in (("ACGTACGTACGTAAGG", 13), ("TCGTACGTACGTAAGG", 14), ("TCGAACGTACGTAAGG", 14), ("GGGTACGTACGTAAGG", 14), ("CAATACGTACGTAAGG", None), ("ACGT", None), ("", None)):
            with self.subTest(letters=letters):
                self.assertEqual(gene.length(letters), length)
        self.assertEqual([run_itsx.reads_of(header) for header in ("a;sample=s1;size=12", "b;size=3;x", "c")], [12, 3, 1])
        self.assertEqual(len(run_itsx.Gene({f"ACGTACGTAC{number:04}": number for number in range(1200)}).known), 1000)

    def test_the_first_parts_are_shorter(self):
        made = [("r", "".join("ACGT"[number >> shift & 3] for shift in range(0, 12, 2)) * 8) for number in range(2500)]
        said = []
        self.cut(made, threads=2, part=1000, said=said.append)
        self.assertEqual(sorted(map(len, self.asked)), [250, 250, 500, 500, 1000])
        self.assertEqual((len(said), all(text.startswith("Finding ITS1 ") for text in said)), (5, True))

    def test_what_is_there_already_is_left_as_it_is(self):
        self.target.write_text("somebody's\n")
        with self.assertRaisesRegex(Failed, "is there already"):
            self.cut([("a", "ACGT" * 20)])
        self.assertEqual((self.target.read_text(), self.asked), ("somebody's\n", []))

    def test_a_part_of_the_answers_is_not_left_for_the_whole(self):
        reads, whole = [(f"r{number}", f"{BEFORE}{'ACGT' * 10}{'ACGT'[number]}{BEHIND}") for number in range(4)], run_itsx.records

        def changed(folder, models, sequences, region):
            later = time.time_ns() + 5 * 10 ** 9
            os.utime(self.source, ns=(later, later))
            return self.ask(folder, models, sequences, region)

        def torn(path):
            passes.append(path)
            for place, record in enumerate(whole(path)):
                if len(passes) == 2 and place == 2:
                    raise OSError(28, "No space left on device")
                yield record
        passes = []
        for what, name, other, error, said in (("the reads are other ones", "ask", changed, Failed, "reads.fa was changed while it was read"),
                                               ("the disk is full", "records", torn, OSError, "No space left"),
                                               ("ITSx failed", "ask", mock.Mock(side_effect=Failed("ITSx failed")), Failed, "ITSx failed")):
            with self.subTest(what), mock.patch.object(run_itsx, name, other), self.assertRaisesRegex(error, said):
                self.cut(reads)
            self.assertEqual(sorted(path.name for path in self.folder.iterdir()), ["package", "reads.fa"])
        self.cut(reads)     # and nothing is in the way of the next run
        self.assertEqual(self.target.read_text(encoding="ascii").count(">"), 4)

    def test_models_that_are_not_whole(self):
        out = self.folder / "F.hmm"
        models = self.folder / "package/itsx/models/F.hmm"
        self.assertEqual(run_itsx.write_models(models, out, ("1_SSU", "2_5.8")), 3)
        self.assertEqual(out.read_text(encoding="ascii").count("NAME"), 3)
        models.write_text(MODELS[:-40], encoding="ascii", newline="\n")
        with self.assertRaisesRegex(Failed, "cut short"):
            self.cut([("a", "ACGT" * 20)])
        self.assertFalse(self.target.exists())

    def test_the_command(self):
        self.source.write_text(f">a\n{BEFORE}{'ACGT' * 10}{BEHIND}\n>b\n{'ACGT' * 10}\n", encoding="ascii", newline="\n")
        for other, code, words in ((None, 0, "2 sequences, 2 of them different, ITSx asked for 2; ITS1 found in 1, in 0 of these shorter than 32 letters"),
                                   (Failed("ITSx failed"), 1, "itsx: ITSx failed"), (Killed("Linux ended ITSx"), 137, "itsx: Linux ended ITSx")):
            said = io.StringIO()
            with self.subTest(code=code), redirect_stderr(said), mock.patch.object(run_itsx, "ask", self.ask if other is None else mock.Mock(side_effect=other)):
                self.assertEqual(run_itsx.main(["--region", "ITS1", str(self.source), str(self.target)]), code)
                self.assertIn(words, said.getvalue())
                self.assertEqual(self.target.exists(), other is None)
                self.target.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
