"""MetaGenus without its programs: the primers, the settings, what is said before the work, the account of every read, the tables,
the samples, the command line. The programs themselves: tests/runtime/check_metagenus.py."""
import contextlib
from dataclasses import fields
import errno
import gzip
import html
import io
import json
import math
import os
from pathlib import Path
import random
import re
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from metapool.genus import analysis, cli, primers, report, route, samples as sample_table, tables, tools
from metapool.genus.genes import GENES, foreign
from metapool.genus.primers import CUSTOM, PAIRS
from metapool.genus.reference import PR2_RANKS, RANKS
from metapool.genus.route import Asv, Found, Sample, Settings
from metapool.genus.words import GenusError, Percent, Text, number
from metapool.platform.process import ProcessCancelled

V34 = PAIRS["V3-V4"]
FORWARD, REVERSE = "CCTACGGGAGGCAGCAG", "GACTACCAGGGTATCTAATCC"      # one spelling of each primer of V3-V4


def in_folder(test: unittest.TestCase) -> Path:
    folder = tempfile.TemporaryDirectory()
    test.addCleanup(folder.cleanup)
    return Path(folder.name)


def letters(source: random.Random, count: int) -> str:
    return "".join(source.choice("ACGT") for _ in range(count))


# Saccharomyces cerevisiae NRRL Y-12632 from the end of the 18S gene to the beginning of the 28S
YEAST = ("CTTGGTCATTTAGAGGAACTAAAAGTCGTAACAAGGTTTCCGTAGGTGAACCTGCGGAAGGATCATTAAAGAAATTTAATAATTTTGAAAATGGATTTTTTTGTTTTGGCAGGAGCATGAGAGCTTTTACTGGGCAAGAAGACAAG"
         "AGATGGAGAGTCCAGTCGGGCCTGCGCTTAAGTGCGCGGTCTTGCTTGGCTTGTAAGTTTCTTTCTTGCTATTCCAAACGGTGAGAGATTTCTGTGCTATTGTTATAGGACAATTAAAACCGTTTCAATACAACACACTGTGGAG"
         "TTTTCATATCTTTGCAACTTTTTCTTTGGGCATTCGAGCAATCGAGGCCCAGAGGTAACAAACACAAACAATTTTATTTATTCATTAAATTTTTGTCAAAAACAAGAATTTTCGTAACTGGAAATTTTAAAAATATTAAAAACTT"
         "TCAACAACGGATCTCTTGGTTCTCGCATCGATGAAGAACGCAGCGAAATGCGATACGTAATGTGAATTGCAGAATTCCGTGAATCATCGAATCTTTGAACGCACATTGCGCCCCTTGGTATTCCAGGGGGCATGCCTGTTTGAGC"
         "GTCATTTCCTTCTCAAACATTCTGTTTGGTAGTGAGTGATACTCTTTGGAGTTAACTTGAAATTGCTGGCCTTTTCATTGGATGTTTTTTTTCCAAAGAGAGGTTTCTCTGCGTGCTTGAGGTATAATGCAAGTACGGTCGTTTT"
         "AGGTTTTACCAACTGCGGCTAATCTTTTTTGTACTGAGCGTATTGGAACGTTATCGATAAGAAGAGAGCGTCTAGGCGAACAATGTTCTTAAAGTTTGACCTCAAATCAGGTAGGAGTACCCGCTGAACTTAAGCATATCAATAA"
         "GCGGAGGAAAAGAAACCAACCGGGATTGCCTTAGTAACGGCGAGTGAAGCGGCAAAAG")


class PrimerTests(unittest.TestCase):
    def test_the_known_pairs_are_whole(self):
        for key, pair in PAIRS.items():
            with self.subTest(pair=key):
                self.assertEqual((pair.key, primers.primer(pair.forward), primers.primer(pair.reverse)), (key, pair.forward, pair.reverse))
                self.assertEqual(primers.pair(key), pair)
                self.assertIn(pair.gene, GENES)
                self.assertTrue(pair.shortest < pair.expected < pair.longest)
                if pair.gene == "ITS":
                    self.assertIn(pair.region, primers.ITS_REGIONS)
                    self.assertEqual(pair.beside, "" if pair.at_the_ends else pair.region)
                else:
                    self.assertEqual((PAIRS[pair.region].region, PAIRS[pair.region].gene, pair.beside), (pair.region, pair.gene, ""))   # a cut is asked for by it

    def test_a_primer_is_read_as_people_write_it(self):
        for text in ("CCTACGGGNGGCWGCAG", "5'-CCTACGGGNGGCWGCAG-3'", " cctacgggnggcwgcag ", "CCT ACG GGN GGC WGC AG", "CCUACGGGIGGCWGCAG"):
            with self.subTest(text=text):
                self.assertEqual(primers.primer(text), V34.forward)
        for text in ("", "ACGT", "CCTACGGGXGGCWGCAG", "A" * 41):
            with self.subTest(text=text), self.assertRaisesRegex(GenusError, "This is no primer"):
                primers.primer(text)

    def test_primers_of_the_users_own_need_everything(self):
        own = primers.pair(CUSTOM, V34.forward, V34.reverse, 100, 300)
        self.assertEqual((own.region, own.expected), (CUSTOM, 200))
        for wrong in ({"reverse": ""}, {"shortest": None}, {"longest": None}):
            with self.assertRaisesRegex(GenusError, "need both sequences"):
                primers.pair(CUSTOM, **{"forward": V34.forward, "reverse": V34.reverse, "shortest": 100, "longest": 300, **wrong})
        for shortest, longest in ((300, 300), (49, 300), (100, 2001)):
            with self.assertRaisesRegex(GenusError, "50 to 2000"):
                primers.pair(CUSTOM, V34.forward, V34.reverse, shortest, longest)
        with self.assertRaises(ValueError):
            primers.pair("V3-V4", forward=V34.forward)
        with self.assertRaises(ValueError):
            primers.pair("V9")
        self.assertEqual(primers.pair("V4", longest=280).longest, 280)

    def test_primers_of_the_users_own_for_another_gene(self):
        letters = {"forward": "GCATCGATGAAGAACGCAGC", "reverse": "TCCTCCGCTTATTGATATGC", "shortest": 200, "longest": 600}
        self.assertEqual((primers.pair(CUSTOM, **letters).gene, primers.pair(CUSTOM, **letters, gene="18S").gene), ("16S", "18S"))
        its = primers.pair(CUSTOM, **letters, gene="ITS", region="ITS2")
        self.assertEqual((its.gene, its.region, its.beside), ("ITS", "ITS2", "ITS2"))
        self.assertEqual(primers.pair(CUSTOM, **letters, gene="ITS", region="ITS2", at_the_ends=True).beside, "")
        with self.assertRaisesRegex(GenusError, "need the region between them: ITS1, ITS2, ITS"):
            primers.pair(CUSTOM, **letters, gene="ITS")
        for wrong in ({"gene": "28S"}, {"key": "V4", "gene": "ITS"}, {"key": "ITS3-ITS4", "region": "ITS1"}):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                primers.pair(**{"key": CUSTOM, **(letters if "key" not in wrong else {}), **wrong})
        self.assertEqual(primers.pair("ITS3-ITS4", gene="ITS", region="ITS2"), PAIRS["ITS3-ITS4"])

    def test_the_yeast_of_bakers(self):
        """Its ITS1 is much longer than that of most fungi: its pairs are lost where the reads are short, and that is said before the work
        (analysis.look_at) only when the number of the pair is not below it."""
        def found(letters):
            return min((sum(one not in primers.IUPAC[wanted] for one, wanted in zip(YEAST[start:], letters)), start) for start in range(len(YEAST) - len(letters) + 1))
        lengths = {}
        for key, one in PAIRS.items():
            if one.gene == "ITS":
                (first, start), (second, end) = found(one.forward), found(primers.reverse_complement(one.reverse))
                self.assertLessEqual(max(first, second), 2, key)
                lengths[key] = end - start - len(one.forward)
                self.assertTrue(one.shortest < lengths[key] <= one.rarely, (key, lengths[key]))
        self.assertEqual((lengths["BITS-B58S3"], lengths["ITS1F-ITS2"], lengths["ITS3-ITS4"], lengths["ITS1F-ITS4"]), (367, 438, 379, 837))

    def test_a_reverse_primer_at_the_very_end_of_the_18s(self):
        """There the sequences of a database that end before it are looked for too (reference._that_end_before)."""
        self.assertEqual({key for key, one in PAIRS.items() if one.tail == "GTCGTAACAAGGTTTCC"}, {"18S-V9", "18S-V9-1389F", "18S-V8-V9"})
        self.assertEqual({one.tail for one in PAIRS.values()}, {"", "GTCGTAACAAGGTTTCC"})
        own = {"forward": "ATAACAGGTCTGTGATGCCCT", "reverse": "CCTTCYGCAGGTTCACCTAC", "shortest": 200, "longest": 500}   # V8f, 1510r
        self.assertEqual([primers.pair("custom", gene=gene, **own).tail for gene in ("18S", "16S")], ["GTCGTAACAAGGTTTCC", ""])

    def test_the_known_pairs(self):
        for key, one in PAIRS.items():
            with self.subTest(pair=key):
                self.assertEqual((one.key, primers.pair(key), primers.primer(one.forward), primers.primer(one.reverse)), (key, one, one.forward, one.reverse))
                self.assertIn(one.gene, GENES)
                self.assertTrue(50 <= one.shortest < one.expected < one.longest <= 2000)
                self.assertTrue(not one.rarely or one.expected < one.rarely < one.longest)
                self.assertTrue(one.region in primers.ITS_REGIONS if one.gene == "ITS" else one.cut_as in PAIRS and PAIRS[one.cut_as].gene == one.gene)
        cut_alike = {key: one.cut_as for key, one in PAIRS.items() if one.gene != "ITS" and one.cut_as != key}
        self.assertEqual(cut_alike, {"V4-2011": "V4", "18S-V9-1389F": "18S-V9"})
        for key, cut_as in cut_alike.items():       # a cut serves only the lengths it has
            self.assertTrue(PAIRS[cut_as].shortest <= PAIRS[key].shortest and PAIRS[key].longest <= PAIRS[cut_as].longest)

    def test_the_linked_adapter_of_a_read(self):
        self.assertEqual(primers.reverse_complement("ACGTRYSWKMBDHVN"), "NBDHVKMWSRYACGT")
        self.assertEqual(primers.linked("AACC", "GGTR"), "^AACC...YACC")

    def test_where_a_primer_begins(self):
        self.assertEqual(primers.start_of(FORWARD + "TT", V34.forward, 0.1), 0)
        self.assertEqual(primers.start_of("ACGTA" + FORWARD + "TT", V34.forward, 0.1), 5)
        self.assertIsNone(primers.start_of("A" * 13 + FORWARD, V34.forward, 0.1))       # later than is looked for
        self.assertIsNone(primers.start_of(FORWARD[:-1], V34.forward, 0.1))             # the read ends within it
        one_error = "G" + FORWARD[1:]
        self.assertEqual(primers.start_of(one_error, V34.forward, 0.1), 0)
        self.assertIsNone(primers.start_of(one_error, V34.forward, 0.05))
        self.assertIsNone(primers.start_of(FORWARD.replace("G", "N", 2), V34.forward, 0.1))      # an N of the read is no match

    def test_an_n_of_a_primer_is_no_letter_of_its_own(self):
        """cutadapt takes the share of errors of the letters that say something, and this look must not promise
        more: the V4 reverse primer has 20 letters with one N, and the pinned cutadapt allows one error, not two."""
        reverse = primers.PAIRS["V4"].reverse                       # GGACTACNVGGGTWTCTAAT
        plain = "".join({"N": "A", "V": "G", "W": "T"}.get(letter, letter) for letter in reverse)
        self.assertEqual(primers.start_of(plain, reverse, 0.1), 0)
        one = {"A": "C", "C": "A", "G": "T", "T": "G"}
        two_wrong = plain[:2] + one[plain[2]] + plain[3:12] + one[plain[12]] + plain[13:]
        self.assertIsNone(primers.start_of(two_wrong, reverse, 0.1))
        one_wrong = two_wrong[:12] + plain[12:]
        self.assertEqual(primers.start_of(one_wrong, reverse, 0.1), 0)                           # one error: it is there
        with_n = one_wrong[:7] + one[plain[7]] + one_wrong[8:]       # and another letter where the primer has N
        self.assertEqual(primers.start_of(with_n, reverse, 0.1), 0)  # the N fits it, so this is still one error


class SettingsTests(unittest.TestCase):
    def test_every_setting_says_what_it_is_and_its_usual_value_is_within_its_limits(self):
        usual = Settings(V34)
        for item in fields(Settings):
            if item.name != "pair":
                with self.subTest(setting=item.name):
                    self.assertTrue(item.metadata["text"])
                    self.assertTrue(set(item.metadata["genes"]) <= set(GENES) and set(item.metadata["otherwise"]) <= set(item.metadata["genes"]))
                    self.assertIsInstance(getattr(usual, item.name), (bool, int, float, str))
        self.assertEqual(usual.options(), [])
        self.assertEqual(analysis.changed(usual), {})
        self.assertEqual(analysis.changed(Settings(primers.pair("V4", longest=280), seed=5)), {"seed": [5, 1], "length": ["200-280", "200-300"]})

    def test_a_setting_of_another_gene_changes_nothing_and_is_not_said(self):
        self.assertEqual(analysis.changed(Settings(V34, genes_cut=False, species_identity=97.0, seed=5)), {"seed": [5, 1]})
        self.assertEqual(Settings(V34, genes_cut=False, species_identity=97.0, seed=5).options(), ["--seed", "5"])
        its = Settings(PAIRS["ITS3-ITS4"], genes_cut=False, organelles=False)
        self.assertEqual((analysis.changed(its), its.region, its.names_species), ({"genes_cut": [False, True]}, "", True))
        self.assertEqual([Settings(PAIRS[key]).region for key in ("ITS1F-ITS2", "ITS86F-ITS4", "ITS1F-ITS4", "BITS-B58S3", "V4", "18S-V9")],
                         ["ITS1", "ITS2", "ITS", "", "", ""])
        self.assertEqual([Settings(PAIRS[key], species_identity=share).names_species for key, share in (("ITS3-ITS4", 0.0), ("V4", 98.5), ("18S-V4", 98.5))], [False] * 3)
        with self.assertRaisesRegex(GenusError, "leave out what is not a fungus|shorter ITS region"):
            Settings(PAIRS["ITS3-ITS4"], shortest_region=5)
        words = {gene: route.about(next(item for item in fields(Settings) if item.name == "other_domains"), gene) for gene in GENES}
        self.assertEqual(len(set(words.values())), 3)

    def test_the_shortest_region_where_the_primers_stand_at_its_ends(self):
        """There ITSx has nothing to cut off: what lies between the primers is the region."""
        ends = PAIRS["BITS-B58S3"]
        self.assertEqual([Settings(ends).shortest, Settings(ends, shortest_region=150).shortest, Settings(primers.pair("BITS-B58S3", shortest=170), shortest_region=150).shortest,
                          Settings(PAIRS["ITS3-ITS4"], shortest_region=300).shortest, Settings(V34, shortest_region=500).shortest], [50, 150, 170, 190, 350])
        for files, options in ((("a", "b"), ("--fastq_minmergelen", "--fastq_maxmergelen")), (("a",), ("--fastq_minlen", "--fastq_maxlen"))):
            folder, told = in_folder(self), []
            for name in files:
                (folder / name).write_text("")

            def run(step, where, program, *argv, sample, failed=None):
                told.extend(map(str, argv))
                for name in re.findall(r"s1\.\S+", " ".join(map(str, argv))):
                    (where / name).write_text('{"read_counts": {"input": 0, "output": 0, "filtered": {"too_short": 0}}}' if name.endswith(".json") else "")
            with self.subTest(files=files), mock.patch.object(route.os, "symlink"):
                route.one_sample(run, folder, 1, Sample("s", tuple(folder / name for name in files)), Settings(ends, shortest_region=150))
                self.assertEqual([told[told.index(option) + 1] for option in options], ["150", "650"])

    def test_a_value_out_of_its_limits_is_refused_in_words(self):
        with self.assertRaises(GenusError) as refused:
            Settings(V34, expected_errors=99.0)
        self.assertEqual(str(refused.exception), "expected errors allowed in a merged read: from 0.1 to 10.0, not 99.0")

    def test_the_command_line_reads_every_changed_setting_back(self):
        """The window gives the command line only what is not usual: nothing may be lost on the way."""
        changed = {}
        for item in fields(Settings):
            if item.name != "pair":
                changed[item.name] = (not item.default if isinstance(item.default, bool) else "-Metazoa, Apis mellifera" if isinstance(item.default, str) else
                                      item.metadata["high"] if item.default != item.metadata["high"] else item.metadata["low"])
        usual = Settings(V34)
        for pair in (V34, PAIRS["18S-V4"], PAIRS["ITS3-ITS4"]):
            args = cli.parser().parse_args(["check", "--samples", "x", "--reference", "y", "--pair", pair.key, *Settings(pair, **changed).options()])
            with self.subTest(pair=pair.key):
                self.assertEqual({name: getattr(args, name) for name in changed}, {
                    item.name: changed[item.name] if pair.gene in item.metadata["genes"] else getattr(usual, item.name) for item in fields(Settings) if item.name != "pair"})
        args = cli.parser().parse_args(["run", "--samples", "x", "--reference", "y", "--pair", "V3-V4", "--out", "z"])
        self.assertEqual(Settings(V34, **{name: getattr(args, name) for name in changed}), Settings(V34))


class PrimersOffTests(unittest.TestCase):
    """What cutadapt is told: its own rules for what is not said are part of an analysis."""

    def lengths(self, paired: bool = True, **settings) -> list:
        told = route.primers_off(Settings(V34, **settings), paired)
        return [told[place + 1] if option in told and (place := told.index(option)) + 1 else None for option in ("-l", "-L")]

    def test_a_length_of_one_mate_does_not_cut_the_other(self):
        """cutadapt shortens R2 like R1 when only R1 has a length (its -L: «Default: same as for R1»)."""
        self.assertEqual(self.lengths(), [None, None])
        self.assertEqual(self.lengths(length_1=250), [250, route.UNCUT])
        self.assertEqual(self.lengths(length_2=200), [None, 200])
        self.assertEqual(self.lengths(length_1=250, length_2=200), [250, 200])
        self.assertEqual(self.lengths(paired=False, length_1=250, length_2=200), [250, None])

    def test_the_primers_as_the_reads_have_them(self):
        ends = {(paired, cut): route.primers_off(Settings(V34, primers_cut=cut), paired) for paired in (True, False) for cut in (True, False)}
        self.assertEqual([told.count("--discard-untrimmed") for told in ends.values()], [0, 1, 0, 1])
        self.assertEqual(ends[True, False][:4], ["-a", primers.linked(V34.forward, V34.reverse), "-A", primers.linked(V34.reverse, V34.forward)])
        self.assertEqual(ends[True, True][:4], ["-a", primers.reverse_complement(V34.reverse), "-A", primers.reverse_complement(V34.forward)])
        self.assertEqual(ends[False, False][:2], ["-g", primers.linked(V34.forward, V34.reverse)])
        self.assertEqual(ends[False, True][0], "-e")
        turned = [route.primers_off(Settings(V34, primers_cut=cut, both_directions=True), True)[-1] for cut in (False, True)]
        self.assertEqual(turned, ["--revcomp", "--pair-filter=any"])


class LookTests(unittest.TestCase):
    """The first reads of a sample, before anything is done with them."""

    def setUp(self):
        self.folder, self.source = in_folder(self), random.Random(20261224)

    def pair(self, one: str, two: str, *, middle=400, length=250) -> tuple[str, str]:
        gene = one + letters(self.source, middle) + primers.reverse_complement(two)
        return gene[:length], primers.reverse_complement(gene)[:length]

    def sample(self, pairs, *, single=False, packed=True, name="s") -> Sample:
        files = []
        for mate in range(1 if single else 2):
            text = "".join(f"@r{number}\n{reads[mate]}\n+\n{'F' * len(reads[mate])}\n" for number, reads in enumerate(pairs)).encode()
            path = self.folder / f"{name}_{mate + 1}.fastq{'.gz' if packed else ''}"
            path.write_bytes(gzip.compress(text) if packed else text)
            files.append(path)
        return Sample(name, tuple(files))

    def said(self, sample, settings=Settings(V34), middle=400) -> tuple[dict, list[tuple[str, str]]]:
        found, said = analysis.look_at(sample, settings, middle)
        return found, [(kind, text.text.split(":")[0].split(".")[0]) for kind, text in said]

    def test_good_reads_say_nothing(self):
        found, said = self.said(self.sample([self.pair(FORWARD, REVERSE) for _ in range(20)]))
        self.assertEqual((found, said), ({"label": "s", "primers": 1.0, "turned": 0.0, "lengths": [250, 250]}, []))
        self.assertEqual(self.said(self.sample([self.pair(FORWARD, REVERSE) for _ in range(20)], packed=False))[1], [])

    def test_reads_in_both_directions(self):
        def single(one, two):
            return (one + letters(self.source, 400) + primers.reverse_complement(two),)
        for given, one_file in ((self.pair, False), (single, True)):
            with self.subTest(one_file=one_file):
                mixed = self.sample([given(FORWARD, REVERSE) if number % 4 < 3 else given(REVERSE, FORWARD) for number in range(400)], single=one_file)
                self.assertEqual(self.said(mixed)[1], [("warning", "A part of the reads runs the other way, the reverse primer first; these are left out")])
                self.assertEqual(self.said(mixed, Settings(V34, both_directions=True))[1], [])
                turned = self.sample([given(REVERSE, FORWARD) for _ in range(20)], single=one_file)
                self.assertEqual(self.said(turned)[1], [("problem", "A part of the reads runs the other way")])
                self.assertEqual(self.said(turned, Settings(V34, both_directions=True))[1], [])

    def test_letters_before_the_primers_other_primers_and_none(self):
        late = self.sample([tuple("ACGTAC" + read for read in self.pair(FORWARD, REVERSE)) for _ in range(20)])
        self.assertEqual(self.said(late)[1], [("problem", "There are letters before the primers (a barcode or a spacer)")])
        other = self.sample([self.pair("GTGCCAGCAGCCGCGGTAA", "GGACTACAAGGGTATCTAAT", middle=253) for _ in range(20)])
        found, said = analysis.look_at(other, Settings(V34), 400)
        self.assertEqual((said[0][0], said[0][1].values), ("problem", {"pair": "515F/806R, V4"}))
        self.assertEqual(self.said(other, Settings(PAIRS["V4"]), 253)[1], [])
        found, said = analysis.look_at(other, Settings(PAIRS["ITS3-ITS4"]), 335)
        self.assertEqual((said[0][0], said[0][1].values), ("problem", {"pair": "515F/806R, V4 (16S)"}))      # of another gene
        begun = self.sample([self.pair("TTGTACACACCGCCC", "CCTTCTGCAGGTTCACCTAC", middle=130, length=150) for _ in range(20)])
        found, said = analysis.look_at(begun, Settings(PAIRS["18S-V9"]), 130)       # 1391F begins two letters later in them: no spacer
        self.assertEqual((said[0][0], said[0][1].values), ("problem", {"pair": "1389F/1510R, 18S-V9"}))
        none = self.sample([self.pair("", "") for _ in range(20)])
        self.assertEqual(self.said(none)[1], [("problem", "The primers are not at the beginning of the reads")])
        self.assertEqual(self.said(none, Settings(V34, primers_cut=True))[1], [])

    def test_a_library_of_two_markers(self):
        """What the other primers copied is left out, and said; it does not stop the analysis of these."""
        first, second = PAIRS["ITS1F-ITS2"], PAIRS["ITS3-ITS4"]

        def mixed(ones, twos, rubbish=0):
            return self.sample([*(self.pair(first.forward, first.reverse, middle=240) for _ in range(ones)), *(self.pair(second.forward, second.reverse, middle=335) for _ in range(twos)),
                                *(self.pair("", "") for _ in range(rubbish))])
        begins, fewer = "A part of the reads begins with other primers, {pair}; these are left out", "Fewer than half of the reads begin with these primers; the others are left out"
        for counts, pair, wanted in (((60, 35, 5), first, [("warning", begins)]), ((60, 35, 5), second, [("warning", begins)]), ((96, 4), first, []),
                                     ((96, 4), second, [("problem", "The reads begin with other primers, {pair}")]), ((30, 5, 65), first, [("warning", fewer)]),
                                     ((60, 0, 40), first, []), ((5, 5, 90), first, [("problem", "The primers are not at the beginning of the reads")])):
            with self.subTest(counts=counts, pair=pair.key):
                found, said = analysis.look_at(mixed(*counts), Settings(pair), pair.expected)
                said = [(kind, text) for kind, text in said if "cannot be merged" not in text.text]
                self.assertEqual([(kind, text.text.split(":")[0].split(".")[0]) for kind, text in said], wanted)
                other = second if pair is first else first
                self.assertEqual([text.values for _, text in said if "{pair}" in text.text], [{"pair": f"{other.names}, {other.region}"}] * sum("{pair}" in text for _, text in wanted))

    def test_a_sample_with_few_copies_of_the_chosen_marker_does_not_stop_the_others(self):
        """The shares of the two markers differ from sample to sample; the library is one."""
        first, second = PAIRS["ITS1F-ITS2"], PAIRS["ITS3-ITS4"]

        def mixed(name, ones, twos, rubbish=0):
            return self.sample([*(self.pair(first.forward, first.reverse, middle=240, length=301) for _ in range(ones)), *(self.pair("", "", length=301) for _ in range(rubbish)),
                                *(self.pair(second.forward, second.reverse, middle=335, length=301) for _ in range(twos))], name=name)

        def said(*samples):
            manifest = {"id": "unite", "gene": "ITS", "files": {"whole": {"sintax_mb": 900, "length": {"middle": 550}, "domains": {"Fungi": 9, "Viridiplantae": 3}}}}
            job, room = analysis.Job("x", list(samples), Settings(second), Path("ref"), self.folder, self.folder), mock.Mock(free=500 << 30)
            with mock.patch.multiple(analysis, available_mb=lambda: 8000, planning_room=lambda path: room, disk_room=lambda path: room, charts_here=lambda: True, itsx_here=lambda: True):
                found = analysis.ready(job, manifest, lambda: None)
            return [str(text) for text in found.problems], [str(text) for text in found.warnings][:-1]      # the last: there is no negative control
        both, few, none, rare = mixed("both", 60, 40), mixed("few", 91, 9), mixed("none", 100, 0), mixed("rare", 40, 5, 55)
        others, fewer = "A part of the reads begins with other primers, ITS1F/ITS2, ITS1; these are left out. Analyse them by themselves: ", "Fewer than half of the reads begin with these primers; the others are left out: "
        self.assertEqual(said(both, few), ([], [others + "both, few"]))
        self.assertEqual(said(few), (["The reads begin with other primers, ITS1F/ITS2, ITS1: few"], []))        # nothing says that there are two markers
        problems, warnings = said(both, few, none, rare)
        self.assertEqual((problems, warnings), (["The reads begin with other primers, ITS1F/ITS2, ITS1: none", "The other samples are in order and can be analysed without these: 3"],
                                                [others + "both, few", fewer + "rare"]))

    def test_nearly_the_same_primers_are_no_other_ones(self):
        """Reads with an error too many for the chosen pair may still fit another way of writing it."""
        self.assertTrue(primers.alike(PAIRS["gITS7-ITS4"].forward, PAIRS["ITS86F-ITS4"].forward) and not primers.alike(PAIRS["V4"].forward, V34.forward))
        found = primers.look([("ACGT" * 20, "ACGT" * 20)] * 10, PAIRS["V4"], 0.1)
        self.assertEqual((found["found"], "V4-2011" in found["others"], "V4" in found["others"], "V3-V4" in found["others"]), (0.0, False, False, True))
        self.assertEqual(set(found["others"].values()), {0.0})

    def test_primers_said_to_be_cut_off_but_there(self):
        sample = self.sample([self.pair(FORWARD, REVERSE) for _ in range(20)])
        self.assertEqual(self.said(sample, Settings(V34, primers_cut=True))[1], [
            ("problem", "The primers are still on the reads, though the settings say they were cut off")])

    def test_reads_that_cannot_meet_or_hardly_meet(self):
        short = self.sample([self.pair(FORWARD, REVERSE, length=200) for _ in range(20)])
        found, said = analysis.look_at(short, Settings(V34), 400)
        self.assertEqual((said[0][0], said[0][1].values), ("problem", {"first": 183, "second": 179, "middle": 400}))
        hardly = self.sample([self.pair(FORWARD, REVERSE, length=226) for _ in range(20)])
        found, said = analysis.look_at(hardly, Settings(V34), 400)
        self.assertEqual((said[0][0], said[0][1].values), ("warning", {"count": 14}))
        cut = self.sample([self.pair(FORWARD, REVERSE) for _ in range(20)])
        self.assertEqual(self.said(cut, Settings(V34, length_2=150))[1][0][0], "problem")

    def test_a_long_its_region_that_the_reads_cannot_span_is_told_before(self):
        its = PAIRS["ITS3-ITS4"]
        for length, said in ((250, 450), (301, None)):          # one fungus in fifty has more than 480 letters there
            sample = self.sample([self.pair(its.forward, its.reverse, middle=335, length=length) for _ in range(20)])
            found = analysis.look_at(sample, Settings(its), its.expected)[1]
            with self.subTest(length=length):
                self.assertEqual([(kind, text.values["count"]) for kind, text in found], [("warning", said)] if said else [])

    def test_lengths_that_the_user_narrowed_are_the_ones_that_are_expected(self):
        """The usual length of the pair may lie outside: reads that span what is asked for are long enough."""
        short = primers.pair("ITS1F-ITS2", shortest=100, longest=180)
        self.assertEqual([one.expected for one in (short, primers.pair("ITS1F-ITS2"), primers.pair("ITS1F-ITS2", shortest=300, longest=500), primers.pair("ITS1F-ITS2", longest=260))],
                         [140, 240, 400, 240])
        sample = self.sample([self.pair(short.forward, short.reverse, middle=150, length=125) for _ in range(20)])
        self.assertEqual(analysis.look_at(sample, Settings(short), short.expected)[1], [])
        v4 = primers.pair("18S-V4", longest=430)            # what is longer is not wanted, and is no loss
        sample = self.sample([self.pair("CCAGCAGCCGCGGTAATTCC", "ACTTTCGTTCTTGATCGA", middle=380, length=250) for _ in range(20)])
        self.assertEqual(analysis.look_at(sample, Settings(v4), v4.expected)[1], [])

    def test_a_long_v4_of_the_18s_that_the_reads_cannot_span_is_told_before(self):
        v4 = PAIRS["18S-V4"]
        for length, said in ((250, 452), (301, None)):          # few are longer than 500 letters: reads of 300 letters are enough
            sample = self.sample([self.pair("CCAGCAGCCGCGGTAATTCC", "ACTTTCGTTCTTGATCGA", middle=380, length=length) for _ in range(20)])
            found = analysis.look_at(sample, Settings(v4), v4.expected)[1]
            with self.subTest(length=length):
                self.assertEqual([(kind, text.values["count"], "eukaryotes in which" in text.text) for kind, text in found], [("warning", said, True)] if said else [])

    def test_one_file_whose_reads_hold_both_primers(self):
        single = self.sample([(FORWARD + letters(self.source, 400) + primers.reverse_complement(REVERSE),) for _ in range(20)], single=True)
        found, said = self.said(single)
        self.assertEqual((found["primers"], found["lengths"], said), (1.0, [438], []))

    def test_a_negative_control_may_have_no_reads_or_a_few_of_anything(self):
        """It says nothing about the settings: an analysis of good samples does not wait for its control to be better."""
        good, junk = [self.pair(FORWARD, REVERSE) for _ in range(20)], [self.pair("", "") for _ in range(20)]
        for reads, words in (([], "Negative controls without a single read"), (junk, "In these negative controls most reads do not begin with the primers"),
                             ([tuple(read[:35] for read in pair) for pair in good], "In these negative controls most reads do not begin with the primers")):
            for packed in (True, False):
                sample = self.sample(reads, packed=packed)
                sample.control = True
                found, said = analysis.look_at(sample, Settings(V34), 400)
                with self.subTest(words=words, packed=packed):
                    self.assertEqual([(kind, text.text.startswith(words)) for kind, text in said], [("warning", True)])
                sample.control = False
                self.assertEqual([kind for kind, _ in analysis.look_at(sample, Settings(V34), 400)[1]], ["problem"])
        control = self.sample(good)
        control.control = True
        self.assertEqual(self.said(control)[1], [])
        self.assertEqual(self.said(control, Settings(V34, primers_cut=True))[1][0][0], "problem")      # this is about the settings
        half = Sample("s", (self.sample(good, name="a").files[0], self.sample([], name="b").files[1]), control=True)
        self.assertEqual(self.said(half)[1], [("problem", "There is not a single read in a file")])
        nothing = self.folder / "nothing.fastq.gz"
        nothing.write_bytes(b"")                                                                      # not even an empty archive
        self.assertEqual(self.said(Sample("s", (nothing, nothing), control=True))[1], [("problem", "A file cannot be read")])

    def test_what_cannot_be_read_is_a_problem_and_not_a_failure(self):
        packed, other, damaged = gzip.compress(b"@r\nAC\n+\nFF\n" * 500), "Cannot be read as FASTQ", "is damaged or was cut short"
        for number, (data, words) in enumerate(((b"\n", other), (b">s\nACGT\n", other), (b"PK\x03\x04", other), (b"\x1f\x8b\x08\x00", damaged),
                                                (packed[:-12], damaged), (packed[:12] + bytes(8) + packed[20:], damaged))):
            path = self.folder / f"{number}.fastq"
            path.write_bytes(data)
            with self.subTest(number=number):
                found, said = analysis.look_at(Sample("s", (path, path)), Settings(V34), 400)
                self.assertEqual((found, said[0][0], len(said)), ({"label": "s"}, "problem", 1))
                self.assertIn(words, said[0][1].text)

    def test_what_is_known_before_the_work_is_said_once_for_all_samples(self):
        good = [self.pair(FORWARD, REVERSE) for _ in range(20)]
        listed = [self.sample(good, name=f"a{number}") for number in range(3)] + [self.sample([self.pair("", "") for _ in range(20)], name=f"b{number}") for number in range(8)]
        manifest = {"id": "silva", "gene": "16S", "files": {"whole": {"sintax_mb": 3200, "length": {"middle": 1450}},
                                             "V3-V4": {"forward": V34.forward, "reverse": V34.reverse, "shortest": 350, "longest": 480, "sintax_mb": 900,
                                                       "length": {"middle": 400}}}}
        job = analysis.Job("x", listed, Settings(V34), Path("ref"), self.folder, self.folder, threads=4)

        class Room:
            free = 500 << 30
        results = mock.Mock(free=500 << 30)
        with mock.patch.object(analysis, "available_mb", return_value=8000), mock.patch.object(analysis, "planning_room", return_value=Room), \
                mock.patch.object(analysis, "disk_room", return_value=results), mock.patch.object(analysis, "charts_here", return_value=True) as charts:
            found = analysis.ready(job, manifest, lambda: None)
            self.assertEqual([str(text).rpartition(": ")[2] for text in found.problems], ["b0, b1, b2, b3, b4, 3 more", "3"])     # 3 others are good
            self.assertEqual([one["label"] for one in found.samples], [sample.label for sample in listed])
            self.assertEqual(len(found.warnings), 1)            # no negative control
            job.samples = [*listed[:2], Sample("k", listed[2].files, control=True)]
            self.assertEqual(analysis.ready(job, manifest, lambda: None), analysis.Findings(samples=mock.ANY))
            charts.return_value = False                         # a Linux without perl failed at the last step
            found = analysis.ready(job, manifest, lambda: None)
            self.assertEqual((found.chart, found.problems), (False, []))
            self.assertIn("the Krona chart is left out", str(found.warnings[0]))
            job.krona = False                                   # nobody asked for it
            self.assertEqual(analysis.ready(job, manifest, lambda: None), analysis.Findings(samples=mock.ANY))
            job.krona, charts.return_value = True, True
            narrow = Settings(primers.pair("V3-V4", "", "", 440, 470))         # the cut's own middle lies outside these lengths
            with mock.patch.object(analysis, "look_at", return_value=({"label": "a0"}, [])) as looked:
                job.settings = narrow
                analysis.ready(job, manifest, lambda: None)
            self.assertEqual({call.args[2] for call in looked.call_args_list}, {455})
            job.settings = Settings(primers.pair(CUSTOM, V34.forward, "GACTACCAGGGTATCTAATCC", 350, 480))
            self.assertIn("silva is not cut for these primers", str(analysis.ready(job, manifest, lambda: None).warnings[0]))
            job.settings, job.memory_mb = Settings(V34), 1000
            self.assertIn("needs about 1.1 GiB of memory, and 1.0 GiB may be used", str(analysis.ready(job, manifest, lambda: None).problems[0]))
            job.memory_mb, Room.free = None, 1 << 30
            self.assertIn("GiB of the Linux disk", str(analysis.ready(job, manifest, lambda: None).problems[0]))
            Room.free, results.free = 500 << 30, 3 << 30
            self.assertEqual([str(text) for text in analysis.ready(job, manifest, lambda: None).problems],
                             [f"The disk of the results folder has 3.0 GiB left, and 4.0 GiB of it must stay free: {self.folder}"])

    def test_what_is_said_before_an_analysis_of_the_its(self):
        its, manifest = PAIRS["ITS3-ITS4"], {"id": "unite", "gene": "ITS", "files": {"whole": {"sintax_mb": 900, "length": {"middle": 550}, "domains": {
            "Fungi": 9, "Viridiplantae": 3}}}}
        job = analysis.Job("x", [self.sample([self.pair(its.forward, its.reverse, length=250) for _ in range(20)])], Settings(its), Path("ref"), self.folder,
                           self.folder, threads=8)
        job.samples.append(Sample("k", job.samples[0].files, control=True))

        class Room:
            free = 500 << 30
        with mock.patch.object(analysis, "available_mb", return_value=8000), mock.patch.object(analysis, "planning_room", return_value=Room), \
                mock.patch.object(analysis, "disk_room", return_value=Room), mock.patch.object(analysis, "charts_here", return_value=True), \
                mock.patch.object(analysis, "itsx_here", return_value=True) as perl:
            def said():
                found = analysis.ready(job, manifest, lambda: None)
                return [str(text) for text in found.problems], [str(text) for text in found.warnings]
            problems, warnings = said()
            self.assertEqual((problems, len(warnings)), ([], 1))        # it is compared whole, and nobody is told to cut it
            self.assertIn("Pairs with more than 450 letters between the primers cannot be merged", warnings[0])
            manifest["files"]["whole"]["domains"] = {"Fungi": 12}
            self.assertIn("unite has only fungi", said()[1][-1])
            first, *others = job.samples                # a letter more or less is said once, with the smallest number
            job.samples = [first, *(self.sample([self.pair(its.forward, its.reverse, length=length) for _ in range(20)], name=f"l{length}")
                                    for length in (251, 249, 252, 220)), *others]
            self.assertEqual([text.partition(" letters")[0][-3:] + text.partition(":")[2] for text in said()[1] if "cannot be merged" in text],
                             ["448 s, l251, l249, l252, k", "390 l220"])
            job.samples = [first, *others]
            perl.return_value = False
            self.assertIn("ITSx needs it", said()[0][0])
            job.settings = Settings(its, genes_cut=False)
            self.assertEqual(said()[0], [])
            perl.return_value, job.settings, job.memory_mb = True, Settings(its), 1000
            self.assertIn("The analysis needs about 1.1 GiB of memory", said()[0][0])
            manifest["gene"] = "18S"
            with self.assertRaisesRegex(GenusError, "copy the ITS, and the reference is of the 18S"):
                analysis.ready(job, manifest, lambda: None)

    def test_groups_that_are_known_by_their_runs(self):
        def said(*given):
            return analysis.confounded([Sample(str(number), (Path("x"),), group, run, control) for number, (group, run, control) in enumerate(given)])
        self.assertTrue(said(("a", "1", False), ("a", "1", False), ("b", "2", False)))
        self.assertTrue(said(("a", "1", False), ("a", "3", False), ("b", "2", False), ("", "1", True)))
        self.assertFalse(said(("a", "1", False), ("b", "1", False), ("b", "2", False)))
        self.assertFalse(said(("a", "1", False), ("b", "1", False)))
        self.assertFalse(said(("a", "", False), ("b", "", False)))
        self.assertFalse(said(("a", "1", False), ("a", "2", False)))


class AccountTests(unittest.TestCase):
    """What the steps leave, read and put together: folder with files as VSEARCH writes them."""
    NAMES = {"ASV1": "d:Bacteria(1.00),k:Bacillati(1.00),p:Bacillota(1.00),c:Bacilli(1.00),o:Lactobacillales(0.99),f:Lactobacillaceae(0.97),g:Lactobacillus(0.79)",
             "ASV2": "d:Bacteria(1.00),k:Bacillati(1.00),p:Cyanobacteriota(1.00),c:Cyanobacteriia(1.00),o:Chloroplast(1.00)",
             "ASV3": "d:Bacteria(1.00),k:Pseudomonadati(1.00),p:Pseudomonadota(1.00),c:Alphaproteobacteria(1.00),o:Rickettsiales(1.00),f:Mitochondria(0.95)",
             "ASV4": "d:Eukaryota(1.00)", "ASV5": "", "ASV6": "d:Bacteria(0.60),k:Bacillati(0.50)",
             "ASV7": "d:Archaea(1.00),k:Methanobacteriati(0.90),p:Methanobacteriota(0.85)", "ASV8": "d:Bacteria(1.00),k:Bacillati(0.95),p:Bacillota(0.95)"}
    READS = {"ASV1": (500, 300, 0), "ASV2": (40, 0, 0), "ASV3": (0, 7, 0), "ASV4": (3, 0, 0), "ASV5": (0, 9, 1), "ASV6": (0, 2, 0),
             "ASV7": (20, 12, 0), "ASV8": (1, 0, 30), "ASV9": (10, 5, 0)}      # ASV9 is a chimera

    def setUp(self):
        self.folder = in_folder(self)
        self.samples = [Sample("bee gut", (Path("a"),), "spring"), Sample("bee; crop", (Path("b"),), "autumn"), Sample("water", (Path("c"),), control=True)]
        merged = [sum(row[place] for row in self.READS.values()) + 5 for place in range(3)]       # five near nothing
        for sample, good in zip(self.samples, merged):
            sample.counts.update({"reads": good + 100, "primers": good + 60, "too short": 10, "no primers": 30, "merged": good + 20, "good": good})
        self.good = merged

    def write(self, *, columns=(2, 0, 1), names=None):
        """The table's columns are not in the samples' order: VSEARCH gives them as it meets them."""
        table = ["#OTU ID\t" + "\t".join(f"s{place + 1}" for place in columns)]
        table += [name + "\t" + "\t".join(str(row[place]) for place in columns) for name, row in self.READS.items()]
        size = {name: sum(row) for name, row in self.READS.items()}
        said = names or [f"{name};size={size[name]}\t{voted}\t+\t" + ",".join(f"{letter}:{one}" for letter, one in route.accepted_names(self.places(voted), 0.8))
                         for name, voted in self.NAMES.items()]
        unique = [*(size[name] for name in size), 5, 3, 3, 2, 1, 1]
        for name, text in (("table.tsv", "\n".join(table)), ("taxonomy.tsv", "\n".join(said)),
                           ("asv.fa", "\n".join(f">{name};size={size[name]}\nACGT{'A' * int(name[3:])}" for name in self.NAMES)),
                           ("chimeras.fa", f">ASV9;size={size['ASV9']}\nTTTT"), ("unique.fa", "\n".join(f">u{number};size={count}\nACGT" for number, count in enumerate(unique)))):
            (self.folder / name).write_text(text + "\n", encoding="ascii")

    @staticmethod
    def places(voted):
        return [(item[0], item[2:].rpartition("(")[0], float(item.rpartition("(")[2][:-1])) for item in voted.split(",") if item]

    def found(self, **settings) -> Found:
        self.write()
        settings = Settings(V34, **settings)
        found = self.read(settings)
        tables.take_out(found, self.samples, settings)
        return found

    def read(self, settings: Settings) -> Found:
        return route.read_found(self.folder, self.samples, settings, RANKS)

    def test_every_read_is_counted_once(self):
        found = self.found()
        self.assertEqual({asv.name: tuple(asv.reads) for asv in found.asvs}, {name: row for name, row in self.READS.items() if name != "ASV9"})
        self.assertEqual({asv.name: asv.gone for asv in found.asvs}, {"ASV1": "", "ASV2": "chloroplast", "ASV3": "mitochondria", "ASV4": "other domain",
                                                                    "ASV5": "no domain", "ASV6": "no domain", "ASV7": "", "ASV8": ""})
        self.assertEqual(found.pool, {"different sequences": 15, "too rare": 9, "reads of the too rare": 27})
        for place, sample in enumerate(self.samples):
            counts = sample.counts
            self.assertEqual(counts["reads"], counts["kept"] + sum(counts[key] for key, _ in tables.left(Settings(V34))))
            self.assertEqual((counts["not merged"], counts["poor"], counts["near nothing"], counts["chimeras"]), (40, 20, 5, self.READS["ASV9"][place]))
        self.assertEqual([sample.counts["kept"] for sample in self.samples], [521, 312, 30])

    def test_repeats_in_small_letters_are_letters_as_the_others(self):
        """VSEARCH's step of denoising writes them so."""
        path, before = self.folder / "asv.fa", [asv.letters for asv in self.found().asvs]
        path.write_text(path.read_text().replace("AAA", "aaa"))
        self.assertIn("aaa", path.read_text())
        self.assertEqual([asv.letters for asv in self.found().asvs], before)

    def test_filters_are_asked_for_and_each_asv_leaves_for_one_reason(self):
        found = self.found(organelles=False, other_domains=False)
        self.assertEqual({asv.gone for asv in found.asvs}, {""})
        self.setUp()
        found = self.found(contaminants=True, asv_reads=33)
        self.assertEqual({asv.name: asv.gone for asv in found.asvs if asv.name in ("ASV7", "ASV8")}, {"ASV7": "few reads", "ASV8": "few reads"})
        self.setUp()
        found = self.found(contaminants=True)       # ASV8: in 1 of 1 control, in 1 of 2 samples
        self.assertEqual([asv.name for asv in found.asvs if asv.gone == "contaminant"], ["ASV8"])
        self.assertFalse(tables.more_in_controls(found.asvs[0], [], [0, 1]))

    def test_names_that_were_to_be_left_out(self):
        def gone(names, **settings):
            self.setUp()
            found = self.found(leave_out=names, **settings)
            return {asv.name for asv in found.asvs if asv.gone == "by name"}, tables.of_no_asv(found, Settings(V34, leave_out=names))
        self.assertEqual(gone("Lactobacillaceae"), ({"ASV1"}, []))
        self.assertEqual(gone(" bacillota,, archaea , "), ({"ASV1", "ASV7", "ASV8"}, []))       # as people write; an ASV of two of them leaves once
        self.assertEqual(gone("Bacillota，Archaea、Nobody"), ({"ASV1", "ASV7", "ASV8"}, ["Nobody"]))
        self.assertEqual(gone("Lactobacillus, Apis mellifera"), (set(), ["Lactobacillus", "Apis mellifera"]))      # a support of 0.79 is no name
        self.assertEqual(gone("chloroplast"), (set(), []))          # it has left already, for what it is
        self.assertEqual(gone("chloroplast", organelles=False), ({"ASV2"}, []))
        self.assertEqual(gone("Bacill, -, bacillota x"), (set(), ["Bacill", "-", "bacillota x"]))       # a name is a whole one
        self.assertEqual(gone(" , "), (set(), []))
        self.assertEqual(sum(sample.counts["by name"] for sample in self.samples), 0)
        self.assertEqual((route.as_compared(" Apis  mellifera"), route.as_compared("Apis_mellifera")), ("apis_mellifera",) * 2)
        asv = Asv("ASV1", "ACGT", [("domain", "Eukaryota:plas", 1.0), ("supergroup", "Archaeplastida:plas", 1.0)], [1])
        self.assertEqual(tables.called(asv, Settings(PAIRS["18S-V4"])), {"eukaryota:plas", "eukaryota", "archaeplastida:plas", "archaeplastida"})

    def test_numbers_that_do_not_agree_stop_the_analysis(self):
        self.write()
        settings = Settings(V34)
        self.samples[0].counts["good"] -= 6             # more reads counted than there are
        with self.assertRaisesRegex(RuntimeError, "more reads were counted than there are"):
            self.read(settings)
        self.samples[0].counts["good"] += 7             # one lost between the samples and all together
        with self.assertRaisesRegex(RuntimeError, "Reads were lost"):
            self.read(settings)
        self.samples[0].counts["good"] -= 1
        found = self.read(settings)
        self.samples[1].counts["reads"] += 1
        with self.assertRaisesRegex(RuntimeError, "do not add up"):
            tables.take_out(found, self.samples, settings)
        (self.folder / "chimeras.fa").write_text("")
        with self.assertRaisesRegex(RuntimeError, "sequences that are not there"):
            self.read(settings)

    def test_a_table_or_a_naming_cut_short_stops_the_analysis(self):
        """A file of a step written to the end of the disk, or a program killed as it wrote: the reads after the
        tear would be counted as «near nothing» and a sequence without its names taken for one of no domain."""
        settings = Settings(V34)
        self.write()
        rows = (self.folder / "table.tsv").read_text(encoding="ascii").splitlines()
        for broken, said in ((rows[:3] + [rows[3].rsplit("\t", 1)[0]] + rows[4:], "is not of this table"),
                             (rows + [rows[2]], "is not of this table"),
                             ([rows[0] + "\ts1"] + rows[1:], "names a sample twice"),
                             (rows[:2] + ["\t".join([rows[2].split("\t")[0], "-7", *rows[2].split("\t")[2:]])] + rows[3:],
                              "fewer than no reads")):
            (self.folder / "table.tsv").write_text("\n".join(broken) + "\n", encoding="ascii")
            with self.assertRaisesRegex(RuntimeError, said):
                self.read(settings)
        self.write()
        said = (self.folder / "taxonomy.tsv").read_text(encoding="utf-8").splitlines()
        for broken, message in ((said[:-1], "did not name every sequence"), (said + [said[0]], "names ASV1")):
            (self.folder / "taxonomy.tsv").write_text("\n".join(broken) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, message):
                self.read(settings)

    def test_names_read_otherwise_than_sintax_cut_them_stop_the_analysis(self):
        self.write(names=["ASV1;size=800\td:Bacteria(1.00),p:Bacillota(0.90)\t+\td:Bacteria"])
        with self.assertRaisesRegex(RuntimeError, "read in two ways"):
            self.read(Settings(V34))

    def test_a_share_printed_like_the_support_counts_as_sintax_counted_it(self):
        """SINTAX prints two digits of a share and compares the whole of it: 43 draws of 54 are printed 0.80 and are below
        0.8. An analysis must not stop at its last step for that, nor call the sequence by a name SINTAX did not accept."""
        voted = "ASV1;size=800\td:Bacteria(1.00),p:Bacillota(0.80),c:Bacilli(0.80),o:Bacillales(0.40)\t+\t"
        for support, accepted in ((0.8, "d:Bacteria"), (0.8, "d:Bacteria,p:Bacillota"), (0.8, "d:Bacteria,p:Bacillota,c:Bacilli"),
                                  (0.803, "d:Bacteria,p:Bacillota"), (0.803, "d:Bacteria")):
            self.write()
            rest = (self.folder / "taxonomy.tsv").read_text(encoding="utf-8").splitlines()[1:]
            rest = [line.rpartition("\t")[0] + "\t" + ",".join(f"{letter}:{name}" for letter, name in route.accepted_names(
                self.places(line.split("\t")[1]), support)) for line in rest]
            (self.folder / "taxonomy.tsv").write_text("\n".join([voted + accepted, *rest]) + "\n", encoding="utf-8")
            asv = self.read(settings := Settings(V34, support=support)).asvs[0]
            with self.subTest(support=support, accepted=accepted):
                self.assertEqual(",".join(f"{rank[0]}:{name}" for rank, name in route.names_that_count(asv, settings)), accepted)
                self.assertEqual([f"{share:.2f}" for _, _, share in asv.places], ["1.00", "0.80", "0.80", "0.40"])   # as SINTAX prints them
        for support, accepted in ((0.8, "d:Bacteria,p:Bacillota,c:Bacilli,o:Bacillales"), (0.79, "d:Bacteria"), (0.81, "d:Bacteria,p:Bacillota"),
                                  (0.8, "d:Bacteria,c:Bacilli")):
            self.write(names=[voted + accepted])
            with self.subTest(support=support, accepted=accepted), self.assertRaisesRegex(RuntimeError, "read in two ways"):
                self.read(Settings(V34, support=support))

    def test_a_name_counts_until_the_first_rank_below_the_support(self):
        places = [("domain", "Bacteria", 1.0), ("phylum", "Bacillota", 0.79), ("genus", "Bacillus", 0.99)]
        self.assertEqual(route.accepted_names(places, 0.8), [("domain", "Bacteria")])
        self.assertEqual(tables.named(Asv("x", "A", places, []), Settings(V34)), ("Bacteria", "domain", ("phylum", "Bacillota", 0.79)))
        self.assertEqual(tables.named(Asv("x", "A", [], []), Settings(V34)), ("", "", None))

    def test_the_tables(self):
        found, out = self.found(), self.folder / "one"
        out.mkdir()
        tables.write_tables(out, found, self.samples, Settings(V34), "x")          # reads in one file: nothing was merged

        def rows(name):
            return [line.split("\t") for line in (out / name).read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows("filters.tsv")[5][0], "too many expected errors or letters N, or another length than the region has")
        for sample in self.samples:
            sample.files *= 2
        out = self.folder / "out"
        out.mkdir()
        tables.write_tables(out, found, self.samples, Settings(V34), "SILVA 144 (V3-V4)")
        self.assertEqual(rows("asv_table.tsv"), [
            ["asv", "bee gut", "bee; crop", "water", "taxonomy"],
            ["ASV1", "500", "300", "0", "Bacteria; Bacillati; Bacillota; Bacilli; Lactobacillales; Lactobacillaceae"],
            ["ASV7", "20", "12", "0", "Archaea; Methanobacteriati; Methanobacteriota"], ["ASV8", "1", "0", "30", "Bacteria; Bacillati; Bacillota"]])
        self.assertEqual((out / "asv.fasta").read_text(), ">ASV1\nACGTA\n>ASV7\nACGTAAAAAAA\n>ASV8\nACGTAAAAAAAA\n")
        genus = rows("taxa/genus_reads.tsv")
        self.assertEqual(genus[1], ["Lactobacillaceae, genus unknown", "500", "300", "0", "Bacteria; Bacillati; Bacillota; Bacilli; Lactobacillales; Lactobacillaceae"])
        self.assertEqual([row[0] for row in rows("taxa/phylum_reads.tsv")], ["phylum", "Bacillota", "Methanobacteriota"])
        for name in ("phylum", "class", "order", "family", "genus"):
            with self.subTest(rank=name):
                counts, shares = rows(f"taxa/{name}_reads.tsv"), rows(f"taxa/{name}_percent.tsv")
                self.assertEqual([sum(int(row[place]) for row in counts[1:]) for place in (1, 2, 3)], [521, 312, 30])
                for place in (1, 2, 3):
                    self.assertAlmostEqual(sum(float(row[place]) for row in shares[1:]), 100, places=2)
        reads = rows("reads.tsv")
        self.assertEqual(dict(zip(reads[0], reads[1])), {
            "sample": "bee gut", "group": "spring", "run": "", "negative_control": "", "reads": "679", "with_primers": "639", "merged": "599", "good": "579",
            "in_asvs": "564", "kept": "521", "kept_percent": "76.73", "asvs": "3", "asvs_present": "2"})
        filters = rows("filters.tsv")
        self.assertEqual((filters[1][0], filters[5][0], filters[-1][:2]), ("reads (pairs) of the files", "too many expected errors or letters N", ["kept", "3"]))
        self.assertEqual(int(filters[1][2]), sum(int(row[2]) for row in filters[2:]))
        self.assertEqual({row[0].split(":")[0].split(" ")[0]: row[1] for row in filters[6:12]}, {
            "chimeras": "1", "near": "", "chloroplasts": "1", "mitochondria": "1", "neither": "1", "not": "2"})
        taxonomy = {row[0]: row for row in rows("taxonomy.tsv")}
        self.assertEqual(taxonomy["asv"][3:9], ["samples_with_reads", "samples_where_present", "state", "name", "rank", "next_name_below_0.8"])
        self.assertEqual(taxonomy["ASV1"][:9], ["ASV1", "5", "800", "2", "2", "kept", "Lactobacillaceae", "family", "genus Lactobacillus (0.79)"])
        self.assertEqual(taxonomy["ASV8"][3:6], ["2", "1", "kept"])         # one read is not presence
        self.assertEqual((taxonomy["ASV2"][5], taxonomy["ASV1"][-1]), ("taken out: chloroplast", "SILVA 144 (V3-V4)"))
        controls = rows("controls.tsv")
        self.assertEqual([row[0] for row in controls], ["asv", "ASV8", "ASV5"])
        self.assertEqual(controls[1], ["ASV8", "Bacillota", "30", "96.7742", "1", "1", "0.1773", "yes", "kept"])

    def test_a_species_stands_in_one_column_and_is_no_name(self):
        """SINTAX is sure of the neighbour when the database lacks the right species: 31 of 31 (docs/amplicon_design.md, 3.2)."""
        path = "d:Bacteria(1.00),p:Bacillota(1.00),c:Bacilli(1.00),o:Lactobacillales(1.00),f:Lactobacillaceae(1.00),g:Lactobacillus(0.95),s:Lactobacillus apis({})"
        self.NAMES = {**self.NAMES, "ASV1": path.format("0.93"), "ASV8": path.format("0.31")}
        found, out = self.found(), self.folder / "out"
        out.mkdir()
        tables.write_tables(out, found, self.samples, Settings(V34), "x")
        titles, *rows = [line.split("\t") for line in (out / "taxonomy.tsv").read_text(encoding="utf-8").splitlines()]
        cells = {row[0]: dict(zip(titles, row)) for row in rows}
        for name, support in (("ASV1", "0.93"), ("ASV8", "0.31")):
            self.assertEqual([cells[name][title] for title in ("name", "rank", "next_name_below_0.8", "species (not confirmed)", "species_support")],
                             ["Lactobacillus", "genus", "", "Lactobacillus apis", support])
        self.assertNotIn("apis", "".join(path.read_text(encoding="utf-8") for path in out.rglob("*.tsv") if path.name != "taxonomy.tsv"))
        self.assertEqual([str(name) for name, _, _ in tables.by_rank(found, self.samples, "genus", Settings(V34))], ["Lactobacillus", "Methanobacteriota, genus unknown"])

    def test_asvs_without_a_name_are_not_lost_from_the_taxa(self):
        found = self.found(other_domains=False)
        self.assertEqual([(str(name), path) for name, path, _ in tables.by_rank(found, self.samples, "phylum", Settings(V34))],
                         [("Bacillota", "Bacteria; Bacillati; Bacillota"), ("Methanobacteriota", "Archaea; Methanobacteriati; Methanobacteriota"),
                          ("no name", ""), ("Eukaryota, phylum unknown", "Eukaryota")])
        for rank in {*RANKS.values(), *PR2_RANKS.values()} - {"domain", "kingdom"}:
            self.assertEqual(tables.without(rank, "X").shown("en"), f"X, {rank} unknown")


class OtherGenesTests(unittest.TestCase):
    """The account and the names of the ITS and the 18S, where they are not those of the 16S."""
    ITS = {letter: rank for letter, rank in RANKS.items() if letter != "d"}
    FUNGUS = "k:Fungi(1.00),p:Ascomycota(1.00),c:Dothideomycetes(1.00),o:Pleosporales(1.00),f:Pleosporaceae(0.99),g:Alternaria({}),s:{}({})"

    def account(self, pair, ranks, names, reads, *, near=(), region=(), **settings):
        """(what is found, the samples, the settings, the folder) of ASVs with these names; `region`: reads in which ITSx found nothing."""
        folder, settings = in_folder(self), Settings(PAIRS[pair], **settings)
        samples = [Sample(f"s {place}", (Path("a"), Path("b"))) for place in range(2)]
        for place, sample in enumerate(samples):
            good = sum(row[place] for row in reads.values()) + (region[place] if region else 0)
            sample.counts.update({"reads": good + 7, "primers": good + 3, "too short": 0, "no primers": 4, "merged": good + 1, "good": good})
        size = {name: sum(row) for name, row in reads.items()}
        said = [f"{name};size={size[name]}\t{voted}\t+\t" + ",".join(f"{letter}:{one}" for letter, one in route.accepted_names(AccountTests.places(voted), 0.8))
                for name, voted in names.items()]
        for name, rows in (("table.tsv", ["#OTU ID\ts1\ts2", *(f"{name}\t{row[0]}\t{row[1]}" for name, row in reads.items())]), ("taxonomy.tsv", said),
                           ("asv.fa", [f">{name};size={size[name]}\nACGT" for name in names]), ("chimeras.fa", []), ("nearest.tsv", near),
                           ("unique.fa", [f">{name};size={count}\nACGT" for name, count in size.items()]),
                           ("samples.fa", [f">r1;sample=s{place + 1};size={row[place]}\nACGT" for row in reads.values() for place in (1, 0) if row[place]])):
            (folder / name).write_text("".join(row + "\n" for row in rows), encoding="utf-8")
        found = route.read_found(folder, samples, settings, ranks)
        tables.take_out(found, samples, settings)
        (folder / "out").mkdir()
        tables.write_tables(folder / "out", found, samples, settings, "x")
        return found, samples, settings, folder / "out"

    @staticmethod
    def rows(path) -> list[dict]:
        titles, *rows = [line.split("\t") for line in path.read_text(encoding="utf-8").splitlines()]
        return [dict(zip(titles, row)) for row in rows]

    def test_a_species_of_the_its_is_named_when_the_nearest_sequence_is_of_it_and_near_enough(self):
        near = "{};size=9\tSH{};tax=k:Fungi,p:Ascomycota,g:Alternaria,s:{};\t{}\t{}"       # the same letters, the length of the alignment
        names = {"ASV1": self.FUNGUS.format("0.98", "Alternaria_alternata", "0.95"),        # near, and of this species among others
                 "ASV2": self.FUNGUS.format("0.98", "Alternaria_alternata", "0.95"),        # of this species, but far
                 "ASV3": self.FUNGUS.format("0.98", "Alternaria_solani", "1.00"),           # the nearest is of another one
                 "ASV4": self.FUNGUS.format("0.98", "Alternaria_solani", "0.60"),           # not sure
                 "ASV5": self.FUNGUS.format("0.98", "Alternaria_solani", "0.90"),           # nothing near at all
                 "ASV6": "k:Fungi(1.00),p:Ascomycota(1.00)", "ASV7": "k:Viridiplantae(1.00),p:Streptophyta(1.00)", "ASV8": "k:Fungi(0.40)"}
        reads = {"ASV1": (50, 30), "ASV2": (40, 0), "ASV3": (0, 9), "ASV4": (8, 8), "ASV5": (8, 0), "ASV6": (0, 6), "ASV7": (5, 5), "ASV8": (0, 4)}
        # 129 of 131 are 98.47 %, which VSEARCH prints as 98.5
        rows = [near.format("ASV1", 1, "Alternaria_tenuissima", 197, 200), near.format("ASV1", 2, "Alternaria_alternata", 394, 400),
                near.format("ASV2", 3, "Alternaria_alternata", 129, 131), near.format("ASV3", 1, "Alternaria_alternata", 180, 180),
                near.format("ASV4", 1, "Alternaria_solani", 200, 200), "ASV5;size=8\t*\t0\t0", "ASV6;size=6\tSH9;tax=k:Fungi,p:Ascomycota;\t99\t100",
                "ASV7;size=10\t*\t0\t0", "ASV8;size=4\t*\t0\t0"]
        found, samples, settings, out = self.account("ITS3-ITS4", self.ITS, names, reads, near=rows, region=(11, 2))
        self.assertEqual([(asv.name, asv.gone) for asv in found.asvs if asv.gone], [("ASV7", "other domain"), ("ASV8", "no domain")])
        columns = "name", "rank", "next_name_not_sure", "nearest_percent", "nearest", "species_as_near"
        self.assertEqual({row["asv"]: tuple(row[title] for title in columns) for row in self.rows(out / "taxonomy.tsv")}, {
            "ASV1": ("Alternaria_alternata", "species", "", "98.50", "Alternaria_alternata", "2"),
            "ASV2": ("Alternaria", "genus", "species Alternaria_alternata (0.95)", "98.47", "Alternaria_alternata", "1"),
            "ASV3": ("Alternaria", "genus", "species Alternaria_solani (1.00)", "100.00", "Alternaria_alternata", "1"),
            "ASV4": ("Alternaria", "genus", "species Alternaria_solani (0.60)", "100.00", "Alternaria_solani", "1"),
            "ASV5": ("Alternaria", "genus", "species Alternaria_solani (0.90)", "", "", ""),
            "ASV6": ("Ascomycota", "phylum", "", "99.00", "Ascomycota", "0"), "ASV7": ("Streptophyta", "phylum", "", "", "", ""),
            "ASV8": ("", "", "kingdom Fungi (0.40)", "", "", "")})
        self.assertEqual(sorted(path.stem for path in (out / "taxa").glob("*_reads.tsv")), ["class_reads", "family_reads", "genus_reads", "order_reads", "phylum_reads", "species_reads"])
        species = {row["species"]: (row["s 0"], row["s 1"]) for row in self.rows(out / "taxa/species_reads.tsv")}
        self.assertEqual(species, {"Alternaria_alternata": ("50", "30"), "Alternaria, species unknown": ("56", "17"), "Ascomycota, species unknown": ("0", "6")})
        self.assertEqual([(row["good"], row["with_the_its_region"], row["in_asvs"], row["kept"]) for row in self.rows(out / "reads.tsv")],
                         [("122", "111", "111", "106"), ("64", "62", "62", "53")])
        said = {row["what"]: row["reads"] for row in self.rows(out / "filters.tsv")}
        self.assertEqual((said["no ITS region was found in them, or a shorter one than was asked for"], said["no fungi"], said["not named even to a kingdom"]), ("13", "10", "4"))
        # the same names when no species is asked for: they stand apart, as with the other genes
        _, _, settings, out = self.account("ITS3-ITS4", self.ITS, names, reads, region=(11, 2), species_identity=0.0)
        row = self.rows(out / "taxonomy.tsv")[0]
        self.assertEqual((row["name"], row["species (not confirmed)"], "nearest" in row, (out / "taxa/species_reads.tsv").exists()),
                         ("Alternaria", "Alternaria_alternata", False, False))

    def test_the_nearest_that_is_shown_agrees_with_the_name(self):
        """A yeast that lived on a palm: the palm of the database has its ITS, and stands first in the alphabet."""
        def path(*names):
            return dict(zip("kpfgs", names))
        palm, yeast = path("Viridiplantae", "Streptophyta", "Arecaceae", "Chamaerops", "Chamaerops_humilis"), path("Fungi", "Ascomycota", "Trichomonascaceae", "Starmerella", "Starmerella_apicola")
        other, short = path("Fungi", "Ascomycota", "Trichomonascaceae", "Starmerella", "Starmerella_bacillaris"), path("Fungi", "Ascomycota", "Trichomonascaceae")
        for names, own, shown in (([palm, yeast], "kpf", "Starmerella_apicola"), ([palm, yeast], "", "Chamaerops_humilis"), ([short, other], "kpfg", "Starmerella_bacillaris"),
                                  ([short, other], "kp", "Starmerella_bacillaris"), ([other, yeast, palm, yeast], "kpfg", "Starmerella_apicola"),
                                  ([other, yeast], "kpfg", "Starmerella_apicola"), ([other, yeast, yeast, palm, palm, palm], "kpfgs", "Starmerella_apicola"), ([short], "k", "Trichomonascaceae")):
            with self.subTest(names=[list(one.values())[-1] for one in names], own=own):
                self.assertEqual(route.shown_of(names, {rank: yeast[rank] for rank in own}), shown)

    def test_a_table_of_the_nearest_that_does_not_fit_stops_the_analysis(self):
        name = self.FUNGUS.format("0.98", "Alternaria_alternata", "0.95")
        names, reads = {"ASV1": name, "ASV2": name}, {"ASV1": (5, 3), "ASV2": (2, 6)}
        row, rest = "{};size=8\tSH1;tax=k:Fungi,s:Alternaria_alternata;\t{}\t100", "ASV2;size=8\t*\t0\t0"
        not_of_all = "did not say what is nearest to every ASV, or named one that is not there"
        for near, said in (([row.format("ASV1", 99)], not_of_all), ([], not_of_all), ([row.format("ASV1", 99), rest, row.format("ASV3", 99)], not_of_all),
                           ([row.format("ASV1", 99), rest, row.format("ASV1", 98)], "of different likeness")):
            with self.subTest(said=said), self.assertRaisesRegex(RuntimeError, said):
                self.account("ITS3-ITS4", self.ITS, names, reads, near=near)

    def test_a_species_is_named_from_the_very_number_that_was_asked_for(self):
        """The likeness is a quotient of whole numbers, and the setting is written with a point: neither is a hair above or below the other."""
        names, reads = {"ASV1": self.FUNGUS.format("0.98", "Alternaria_alternata", "0.95")}, {"ASV1": (5, 3)}
        for same, length, asked, named, shown in ((991, 1000, 99.1, True, "99.10"), (1982, 2000, 99.1, True, "99.10"), (990, 1000, 99.1, False, "99.00"), (97, 100, 97.0, True, "97.00"),
                                                  (525, 533, 98.5, False, "98.49"), (199, 200, 99.5, True, "99.50"), (2, 3, 66.6, True, "66.66"), (2, 3, 66.7, False, "66.66"),
                                                  (1123, 1131, 99.3, False, "99.29"), (300, 300, 100.0, True, "100.00"), (299, 300, 100.0, False, "99.66")):
            with self.subTest(same=same, length=length, asked=asked):
                found, *_, out = self.account("ITS3-ITS4", self.ITS, names, reads, species_identity=asked,
                                              near=[f"ASV1;size=8\tSH1;tax=k:Fungi,s:Alternaria_alternata;\t{same}\t{length}"])
                self.assertEqual((found.asvs[0].confirmed, self.rows(out / "taxonomy.tsv")[0]["nearest_percent"]), (named, shown))

    def test_what_itsx_gives_back_must_be_parts_of_the_reads(self):
        folder = in_folder(self)
        whole, parts = folder / "whole.fa", folder / "samples.fa"
        whole.write_text(">r1;sample=s1;size=12\nAACCGGTT\n>r2;sample=s1;size=8\nttacgtaa\n>r1;sample=s2;size=3\nGGGCCC\n", encoding="ascii")
        one, two, three = ">r1;sample=s1;size=12\nCCGG\n", ">r2;sample=s1;size=8\nTACGTA\n", ">r1;sample=s2;size=3\nGGGCCC\n"
        for text, wanted in ((one + two + three, True), (two, True), (one + three, True), ("", True), (one.replace("=12", "=1") + two, False), (two + one, False),
                             (one + one, False), (one.replace("CCGG", "CCGA"), False), (one.replace("sample=s1", "sample=s2"), False), (three + three, False)):
            parts.write_text(text, encoding="ascii")
            with self.subTest(text=text):
                self.assertEqual(route.parts_of(whole, parts), wanted)
        sample = Sample("s", (Path("a"), Path("b")))
        sample.counts.update(reads=23, primers=23, merged=23, good=23)

        def itsx(*_, share):
            parts.write_text(one.replace("=12", "=1"), encoding="ascii")
        with self.assertRaisesRegex(RuntimeError, "is not a part of these reads"):
            route.region_alone(itsx, folder, [sample], Settings(PAIRS["ITS3-ITS4"]), 1, lambda *_: None)

    def test_itsx_is_not_asked_about_no_reads_and_not_blamed_for_them(self):
        folder, sample, said = in_folder(self), Sample("s", (Path("a"), Path("b"))), []
        sample.counts.update(reads=90, primers=40, merged=30, good=0)
        (folder / "whole.fa").write_bytes(b"")

        def itsx(what, where, program, *arguments, share):
            said.append(program)
            (where / "samples.fa").write_bytes(b"")
        for good, words in ((0, "No sequence has 8 reads in all samples together, so there is nothing to name. Of 90 reads (pairs) 40 had the primers, 30 were merged "
                                "and 0 were good enough"), (20, "ITSx found no region ITS2 of at least 50 letters in the 20 reads that were good enough")):
            sample.counts["good"] = good
            with self.subTest(good=good), self.assertRaises(GenusError) as refused:
                route.region_alone(itsx, folder, [sample], Settings(PAIRS["ITS3-ITS4"]), 1, lambda *_: None)
            self.assertIn(words, str(refused.exception))
        self.assertEqual(said, ["itsx"])

    def test_reads_as_they_are_have_no_step_of_the_region(self):
        names, reads = {"ASV1": self.FUNGUS.format("0.98", "Alternaria_alternata", "0.95")}, {"ASV1": (5, 3)}
        for pair, settings in (("BITS-B58S3", {}), ("ITS3-ITS4", {"genes_cut": False})):
            *_, settings, out = self.account(pair, self.ITS, names, reads, near=["ASV1;size=8\t*\t0\t0"], **settings)
            self.assertNotIn("with_the_its_region", self.rows(out / "reads.tsv")[0])
            self.assertFalse([row for row in self.rows(out / "filters.tsv") if "ITS region" in row["what"]])
            self.assertEqual([title for _, title in report.parts(settings)], [title for title in report.PART_TITLES if title != "no ITS region"])

    def test_the_nine_ranks_of_pr2(self):
        path = "d:{0}(1.00),k:TSAR{1}(1.00),p:Alveolata{1}(1.00),c:Dinoflagellata{1}(1.00),o:Dinophyceae{1}(1.00),f:Gonyaulacales{1}(1.00),g:Ceratiaceae{1}(0.97)," \
               "s:Tripos{1}(0.93),t:Tripos_fusus{1}(0.92)"
        names = {"ASV1": path.format("Eukaryota", ""), "ASV2": path.format("Eukaryota:plas", ":plas"), "ASV3": path.format("Eukaryota:nucl", ":nucl"),
                 "ASV4": path.format("Eukaryota:mito", ":mito"), "ASV5": "d:Bacteria(1.00)", "ASV6": "d:Eukaryota(0.90),k:TSAR(0.85)", "ASV7": ""}
        found, samples, settings, out = self.account("18S-V4", PR2_RANKS, names, {name: (10 * number, number) for number, name in enumerate(names, 1)})
        self.assertEqual({asv.name: asv.gone for asv in found.asvs}, {"ASV1": "", "ASV2": "chloroplast", "ASV3": "nucleomorph", "ASV4": "mitochondria",
                                                                    "ASV5": "other domain", "ASV6": "", "ASV7": "no domain"})
        self.assertEqual(tables.table_ranks(found.ranks, settings), ("supergroup", "division", "subdivision", "class", "order", "family", "genus"))
        self.assertEqual([row["genus"] for row in self.rows(out / "taxa/genus_reads.tsv")], ["TSAR, genus unknown", "Tripos"])
        row = self.rows(out / "taxonomy.tsv")[0]
        self.assertEqual((row["name"], row["rank"], row["subdivision"], row["species (not confirmed)"], row["species_support"]),
                         ("Tripos", "genus", "Dinoflagellata", "Tripos_fusus", "0.92"))
        _, _, _, out = self.account("18S-V4", PR2_RANKS, names, {name: (10, 1) for name in names}, organelles=False, other_domains=False)
        self.assertEqual({row["state"] for row in self.rows(out / "taxonomy.tsv")}, {"kept"})

    def test_what_is_not_of_the_organisms_that_are_looked_for(self):
        cases = (("16S", {"domain": "Bacteria", "order": "Chloroplast"}, "chloroplast"), ("16S", {"domain": "Bacteria", "family": "Mitochondria"}, "mitochondria"),
                 ("16S", {"domain": "Archaea"}, ""), ("16S", {"domain": "Eukaryota"}, "other domain"), ("16S", {}, "no domain"), ("18S", {"domain": "Eukaryota"}, ""),
                 ("18S", {"domain": "Eukaryota:apic"}, "chloroplast"), ("18S", {"domain": "Eukaryota:chro"}, "chloroplast"), ("18S", {"domain": "Bacteria"}, "other domain"),
                 ("ITS", {"kingdom": "Fungi"}, ""), ("ITS", {"kingdom": "Metazoa"}, "other domain"), ("ITS", {"kingdom": "Eukaryota_kgd_Incertae_sedis"}, "other domain"))
        for gene, names, wanted in cases:
            with self.subTest(gene=gene, names=names):
                self.assertEqual(foreign(GENES[gene], names, True, True), wanted)
                self.assertEqual(foreign(GENES[gene], names, False, False), "")
                self.assertIn(wanted, {"", *(key for key, _ in GENES[gene].gone)})
        self.assertEqual(foreign(GENES["18S"], {"domain": "Eukaryota:plas"}, False, True), "")     # a plastid that may stay is of a eukaryote


class ProgramsTests(unittest.TestCase):
    def test_what_a_program_says_of_its_work_is_told(self):
        said, told = in_folder(self) / "said", []
        said.write_bytes(b"")
        with mock.patch.object(tools, "LOOK", 0.01), tools._shares(said, told.append):
            for text in ("Finding ITS1 3%\r", "Finding ITS1 3%\rFinding ITS1 35%\r", "Finding ITS1 100%\r"):
                said.write_text(text)
                limit = time.monotonic() + 30
                while time.monotonic() < limit and (not told or told[-1] != int(re.findall(r"(\d+)%", text)[-1]) / 100):
                    time.sleep(0.005)
        self.assertEqual(told, [0.03, 0.35, 1.0])
        with tools._shares(said, None):     # nobody asks
            pass

    def test_a_program_that_linux_ended_is_told_from_one_that_failed(self):
        """-9: the program itself; 137: one that it had started (hmmsearch under ITSx)."""
        def ended(code):
            def run(argv, cwd, stdout, stderr):
                stderr.write_text("")
                raise subprocess.CalledProcessError(code, argv)
            return run
        programs = object.__new__(tools.Programs)
        programs._stopped, programs._start = threading.Event(), {"itsx": ["itsx"]}
        for code, words in ((-9, "Linux ended itsx at the step «cut»: most likely the memory ran out"), (137, "Linux ended itsx at the step «cut»"),
                            (1, "itsx failed at the step «cut»: exit code 1")):
            programs.runner = mock.Mock(run=ended(code))
            with self.subTest(code=code), mock.patch.object(tools.signal, "SIGKILL", 9, create=True), self.assertRaises(GenusError) as refused:
                programs("cut", in_folder(self), "itsx")
            self.assertIn(words, str(refused.exception))


class CompareTests(unittest.TestCase):
    """The samples compared: which of them, at what depth, and what is said of the others."""

    def compared(self, rows, *, groups="", controls="", **settings):
        folder = in_folder(self)
        samples = [Sample(f"s{place}", (Path("x"),), groups[place] if groups else "", control=str(place) in controls) for place in range(len(rows))]
        for sample, row in zip(samples, rows):
            sample.counts["asvs"] = sum(row)
        found = Found([Asv(f"ASV{number}", "ACGT", [], list(column)) for number, column in enumerate(zip(*rows), 1)], {}, {})
        done = analysis.compare(folder, found, samples, Settings(V34, draws=5, permutations=99, **settings), lambda: None, lambda share: None)
        return done, sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file()), folder

    def test_samples_with_few_reads_and_controls_are_not_compared(self):
        done, files, folder = self.compared([[900, 600, 0], [500, 700, 40], [300, 1200, 7], [100, 5, 0], [0, 0, 0], [3000, 0, 1]], groups="aabbbb", controls="5")
        self.assertEqual((done["compared"], done["depth"]), ([0, 1, 2], 1240))
        self.assertEqual([str(note) for note in done["notes"]], [
            "Too few reads were kept to compare these samples with the others (below 1,000): s3", "No read was kept of: s4", "A group of one sample cannot be tested: b"])
        self.assertEqual(files, ["alpha.tsv", "beta/bray-curtis.tsv", "beta/bray-curtis_axes.tsv", "beta/jaccard.tsv", "beta/jaccard_axes.tsv", "rarefaction.tsv"])
        self.assertEqual(sorted(done["curves"]), [0, 1, 2, 3])
        self.assertEqual(done["tests"], {})

    def test_groups_are_tested_when_each_has_two_samples(self):
        done, files, folder = self.compared([[900, 600, 0], [900, 700, 0], [30, 1200, 700], [20, 1100, 600], [500, 500, 500]], groups="aabbc")
        self.assertEqual(done["tests"]["jaccard"]["groups"], {"a": 2, "b": 2})
        self.assertEqual((done["tests"]["bray-curtis"]["samples"], done["tests"]["bray-curtis"]["permutations"]), (4, 6))
        self.assertIn("beta/permanova.tsv", files)
        self.assertEqual((folder / "beta/permanova.tsv").read_text().splitlines()[1].split("\t")[1:3], ["a: 2; b: 2", "4"])

    def test_two_samples_have_diversity_and_no_map(self):
        done, files, _ = self.compared([[900, 600], [500, 700]])
        self.assertEqual((done["beta"], files), (None, ["alpha.tsv", "rarefaction.tsv"]))
        self.assertIn("at least three of them are needed with 1,000 reads", str(done["notes"][0]))

    def test_nothing_to_compare(self):
        done, files, _ = self.compared([[90, 60], [50, 70]])
        self.assertEqual((done["compared"], done["depth"], done["alpha"], files), ([], 0, {}, ["rarefaction.tsv"]))
        done, _, _ = self.compared([[90, 60], [50, 70], [40, 80]], sample_reads=0, depth=100)
        self.assertEqual((done["compared"], done["depth"]), ([0, 1, 2], 100))


class FolderTests(unittest.TestCase):
    def test_the_name_of_an_analysis_as_a_folder(self):
        for name, wanted in (("bees 2026", "bees_2026"), ('Пчёлы: "весна"/осень?', "Пчёлы_весна_осень"), ("  ..", "MetaGenus"), ("a" * 80, "a" * 60), ("con/../x", "con_.._x")):
            with self.subTest(name=name):
                self.assertEqual(analysis.folder_name(name), wanted)

    def test_a_result_never_takes_the_place_of_another(self):
        out = in_folder(self)
        made = []
        for number in range(3):
            staging = out / f".staging{number}"
            staging.mkdir()
            (staging / "run.json").write_text(str(number))
            made.append(analysis.publish(staging, out, "x y", lambda: None, self.fail))
        self.assertEqual([path.joinpath("run.json").read_text() for path in made], ["0", "1", "2"])
        self.assertEqual(len(set(made)), 3)
        self.assertEqual(list(out.glob(".*")), [])

    def test_finished_results_wait_for_a_program_that_holds_them(self):
        """OneDrive and an antivirus open new files; Windows does not rename the folder meanwhile (seen: PermissionError 13)."""
        out, said = in_folder(self), []
        (out / ".staging").mkdir()
        with mock.patch.object(analysis.time, "sleep"):
            with mock.patch.object(analysis, "rename_new", side_effect=[PermissionError(13, "held")] * 3 + [None]) as renamed:
                analysis.publish(out / ".staging", out, "x", lambda: None, lambda text, share: said.append(text.text))
            self.assertEqual((renamed.call_count, len(said), set(said)), (4, 3, {"Another program holds a file of the results (OneDrive, an antivirus). Waiting…"}))
            with mock.patch.object(analysis, "rename_new", side_effect=PermissionError(13, "held")) as renamed, \
                    self.assertRaisesRegex(GenusError, "another program has a file of it open"):
                analysis.publish(out / ".staging", out, "x", lambda: None, lambda text, share: None)
            self.assertEqual(renamed.call_count, 2 * analysis.HELD)
            with mock.patch.object(analysis, "rename_new", side_effect=PermissionError(13, "held")), self.assertRaises(ProcessCancelled):
                analysis.publish(out / ".staging", out, "x", mock.Mock(side_effect=ProcessCancelled("stop")), lambda text, share: None)

    def test_unfinished_results_that_are_held_are_deleted_by_the_next_analysis(self):
        work, results = in_folder(self), in_folder(self)
        folder, staging = work / "one", results / f".x{analysis.UNFINISHED}1"
        folder.mkdir()
        staging.mkdir()
        for path in (folder / ".lock", folder / "samples.fa", staging / "report.html"):
            path.touch()
        (folder / analysis.STAGING).write_text(str(staging), encoding="utf-8")
        with mock.patch.object(analysis.shutil, "rmtree", side_effect=PermissionError(13, "held")):
            analysis._clear(folder)
        self.assertEqual(sorted(path.name for path in folder.iterdir()), [".lock", analysis.STAGING])     # the large files are gone at once
        analysis.clear_left(work)
        self.assertEqual((list(work.iterdir()), list(results.iterdir())), ([], []))

    def test_what_a_killed_analysis_left_is_cleared_and_a_running_one_is_not(self):
        from metapool.runtime.store import exclusive_file
        work = in_folder(self)
        for name in ("dead", "alive", "of-another-kind"):
            (work / name / "inside").mkdir(parents=True)
            (work / name / "s1.fq").touch()
        (work / "dead" / ".lock").touch()
        results = work.parent / f"{work.name}-results"
        self.addCleanup(lambda: results.rmdir())
        unfinished = {name: results / f".x{analysis.UNFINISHED}{name}" for name in ("dead", "alive")}
        for name, folder in unfinished.items():
            folder.mkdir(parents=True)
            self.addCleanup(lambda folder=folder: folder.is_dir() and folder.rmdir())
            (work / name / analysis.STAGING).write_text(str(folder), encoding="utf-8")
        with exclusive_file(work / "alive" / ".lock"):
            with mock.patch.object(analysis.shutil, "rmtree", side_effect=OSError("still in use")):
                analysis.clear_left(work)
            self.assertTrue((work / "dead" / ".lock").is_file())            # so it is found the next time
            analysis.clear_left(work)
            self.assertEqual(sorted(path.name for path in work.iterdir()), ["alive", "of-another-kind"])
            self.assertEqual(len(list((work / "alive").iterdir())), 4)
            self.assertEqual(list(results.iterdir()), [unfinished["alive"]])
        analysis.clear_left(work / "nothing")

    def test_a_table_keeps_its_columns_whatever_a_name_holds(self):
        """A tab or a line break inside a name would give the row a column more, or break it in two."""
        folder = in_folder(self)
        tables.write(folder / "t.tsv", ["asv", "name", "reference"],
                     [["ASV1", "Bacillus", "Study\t2026"], ["ASV2", "two\nlines", None], ["ASV3", "  kept  ", 7]])
        lines = (folder / "t.tsv").read_text(encoding="utf-8").splitlines()
        self.assertEqual([len(line.split("\t")) for line in lines], [3, 3, 3, 3])
        self.assertEqual(lines[1:], ["ASV1\tBacillus\tStudy 2026", "ASV2\ttwo lines\t", "ASV3\t  kept  \t7"])

    def test_an_asv_of_exactly_the_share_asked_for_is_present(self):
        settings = Settings(V34, present_reads=5, present_percent=0.07)
        asv = Asv("ASV1", "ACGT", [], [69, 70, 71, 4])
        self.assertEqual([tables.present(asv, place, 100000, settings) for place in range(4)], [False, True, True, False])
        # a control with nothing kept: the contaminant that was taken out is present there, a few stray reads are not
        control = Asv("ASV1", "ACGT", [], [500, 4, 0])
        self.assertEqual([tables.present(control, place, 0, settings) for place in range(3)], [True, False, False])

    def test_the_record_of_a_run_is_json_even_when_the_groups_are_the_same_inside(self):
        """Pseudo-F is infinite when the samples of a group are all alike; `Infinity` is no JSON."""
        tests = {"bray": {"groups": {"a": 2, "b": 2}, "samples": 4, "f": math.inf, "r2": 1.0, "p": 0.333},
                 "jaccard": {"groups": {"a": 2, "b": 2}, "samples": 4, "f": 7.5, "r2": 0.6, "p": 0.333}}
        plain = analysis.plain_tests(tests)
        self.assertIsNone(plain["bray"]["f"])
        self.assertEqual(plain["jaccard"]["f"], 7.5)
        self.assertEqual(plain["bray"]["r2"], 1.0)
        self.assertEqual(json.loads(json.dumps({"groups": plain}, allow_nan=False))["groups"]["bray"]["f"], None)
        with self.assertRaises(ValueError):          # the record is written this way: nothing out of JSON's reach
            json.dumps({"groups": tests}, allow_nan=False)

    def test_a_link_in_the_work_folder_is_left_alone(self):
        """What a link points at was not made by an analysis of ours, so nothing of it is deleted."""
        work, elsewhere = in_folder(self), in_folder(self)
        (elsewhere / "theirs.txt").write_text("not ours", encoding="utf-8")
        (elsewhere / ".lock").touch()
        long_ago = time.time() - 7200
        os.utime(elsewhere / ".lock", (long_ago, long_ago))
        try:
            (work / "link").symlink_to(elsewhere, target_is_directory=True)
        except (OSError, NotImplementedError) as error:      # Windows without the right to make links
            self.skipTest(f"no links here: {error}")
        analysis.clear_left(work)
        self.assertTrue((elsewhere / "theirs.txt").is_file())
        self.assertTrue((work / "link").is_symlink())

    def test_an_analysis_that_begins_beside_another_keeps_its_folder(self):
        """Between the making of its lock and the holding of it another one took it for a dead analysis's."""
        work = in_folder(self)
        for name in ("begins", "died-as-it-began"):
            (work / name).mkdir()
            (work / name / ".lock").touch()
        long_ago = time.time() - 7200
        os.utime(work / "died-as-it-began" / ".lock", (long_ago, long_ago))
        analysis.clear_left(work)
        self.assertEqual([path.name for path in work.iterdir()], ["begins"])
        self.assertTrue((work / "begins" / ".lock").is_file())

    def test_two_analyses_of_one_name_that_end_in_one_instant(self):
        """The name was free when it was looked for and taken when it was given."""
        out, rename = in_folder(self), analysis.rename_new
        (out / ".staging").mkdir()
        (out / ".staging" / "report.html").write_text("mine", encoding="utf-8")

        def taken_first(source, target):
            if not list(out.glob("x_*")):
                Path(target).mkdir()
                (Path(target) / "report.html").write_text("the other's", encoding="utf-8")
            rename(source, target)
        with mock.patch.object(analysis, "rename_new", side_effect=taken_first):
            folder = analysis.publish(out / ".staging", out, "x", lambda: None, lambda text, share: self.fail(text))
        self.assertRegex(folder.name, r"^x_\d{8}-\d{6}_2$")
        self.assertEqual(sorted((path / "report.html").read_text(encoding="utf-8") for path in out.iterdir()), ["mine", "the other's"])
        (out / ".staging").mkdir()
        with mock.patch.object(analysis, "rename_new", side_effect=OSError(errno.ENOSPC, "no room")), self.assertRaisesRegex(OSError, "no room"):
            analysis.publish(out / ".staging", out, "x", lambda: None, lambda text, share: None)


class ManyLostTests(unittest.TestCase):
    def test_pairs_that_could_not_be_merged_are_spoken_of(self):
        def sample(label, primers, lost, files=2, control=False):
            return Sample(label, tuple(Path(str(number)) for number in range(files)), control=control, counts={"primers": primers, "not merged": lost})
        said = analysis.many_lost([sample("a", 100, 25), sample("b", 100, 24), sample("c", 100, 90, control=True), sample("d", 100, 0, files=1), sample("e", 0, 0), sample("f", 1000, 600)])
        self.assertEqual([text.values for text in said], [{"samples": ["a", "f"]}])
        self.assertEqual(analysis.many_lost([sample("b", 100, 24)]), [])


class SamplesTableTests(unittest.TestCase):
    TABLE = "Sample\treads1\treads2\tgroup\trun\tcontrol\nчай 1\ta_R1.fq.gz\ta_R2.fq.gz\t весна  2026 \t1\t\nK\t/data/k 1.fq\t/data/k 2.fq\t\t1\tYes\n"

    def setUp(self):
        self.folder = in_folder(self)
        self.path = self.folder / "samples.tsv"

    def read(self, data):
        self.path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        return sample_table.read(self.path)

    def test_every_way_excel_saves_a_table(self):
        wanted = [("чай 1", "весна 2026", "1", False, 2), ("K", "", "1", True, 2)]
        for encoding in ("utf-8", "utf-8-sig", "utf-16"):
            for between in "\t;,":
                with self.subTest(encoding=encoding, between=between):
                    found = self.read(self.TABLE.replace("\t", between).replace("\n", "\r\n").encode(encoding))
                    self.assertEqual([(one.label, one.group, one.run, one.control, len(one.files)) for one in found], wanted)
        self.assertEqual(found[0].given[0], str(self.folder.absolute() / "a_R1.fq.gz"))     # beside the table
        quoted = self.read('# a remark\nsample,reads1,group\n"a, b","x.fq","g ""1"""\n\n#2,y.fq,\n')
        self.assertEqual([(one.label, one.group) for one in quoted], [("a, b", 'g "1"'), ("#2", "")])

    def test_a_workbook_and_other_tables_are_refused_with_advice(self):
        with self.assertRaisesRegex(GenusError, "CSV UTF-8"):
            self.read(b"PK\x03\x04\x14\x00")
        for text in ("", "sample\treads1\n", "name\treads1\na\tb\n", "sample\treads1\tcolour\na\tb\tc\n", "sample\tsample\treads1\na\tb\tc\n"):
            with self.subTest(text=text), self.assertRaisesRegex(GenusError, "begins with a line of titles"):
                self.read(text)
        with self.assertRaisesRegex(GenusError, "is never closed"):        # the lines after it would be one name
            self.read('sample\treads1\n"a\tx.fq\nb\ty.fq\n')
        for line in ("\tx.fq\t\t", "a\t\t\t", "a\tx.fq\t\tperhaps", "a\tx.fq\t\tno\textra"):
            with self.subTest(line=line), self.assertRaisesRegex(GenusError, "not as its titles say"):
                self.read("sample\treads1\treads2\tcontrol\n" + line + "\n")

    def test_a_table_without_files_marks_the_samples_in_the_list(self):
        known = [Sample("a", (Path("a"),), "old", "7"), Sample("b", (Path("b"),), "old")]
        self.path.write_text("sample;group;control\na;new;yes\nz;other;\n", encoding="utf-8")
        found, named = sample_table.marked(self.path, known)
        self.assertEqual(([(one.label, one.group, one.run, one.control) for one in found], named), ([("a", "new", "7", True), ("b", "old", "", False)], 1))
        self.assertEqual(known[0].group, "old")
        self.path.write_text("sample;group\nx;1\n", encoding="utf-8")
        with self.assertRaisesRegex(GenusError, "names none of the samples"):
            sample_table.marked(self.path, known)
        self.path.write_text("sample;group\na;1\na;2\n", encoding="utf-8")
        with self.assertRaisesRegex(GenusError, "have one name: a"):
            sample_table.marked(self.path, known)

    def test_a_written_table_is_read_the_same(self):
        found = self.read(self.TABLE + '#2\tc.fq\td.fq\t"""old"" one"\t\t\n')
        self.assertEqual((found[2].label, found[2].group), ("#2", '"old" one'))
        sample_table.write(self.folder / "again.tsv", found)
        self.assertEqual(sample_table.read(self.folder / "again.tsv"), found)

    def test_the_names_of_illumina_s_files(self):
        self.assertEqual([sample_table.label(name) for name in ("bee1_S12_L001", "bee1_S3", "S7", "a_S1_L001_x")], ["bee1", "bee1", "S7", "a_S1_L001_x"])

    def test_samples_that_cannot_be_one_analysis(self):
        files = [self.folder / name for name in ("1", "2", "3", "4")]
        for path in files:
            path.touch()
        good = [Sample("a", tuple(files[:2])), Sample("b", tuple(files[2:]))]
        self.assertEqual(sample_table.checked(good), good)
        (self.folder / "1 again").hardlink_to(files[0])                     # one file under two names
        for wrong, said in (([*good, Sample("c", (files[0], self.folder / "9"))], "given twice"), ([Sample("a", (self.folder / "9",))], "There is no file"),
                            ([Sample("a", (files[0], self.folder / "1 again"))], "given twice"), ([Sample("a", (files[0],)), Sample("b", (self.folder / "1 again",))], "given twice"),
                            ([Sample("a", (files[0], files[0]))], "given twice"), ([Sample("a", tuple(files[:2])), Sample("a", tuple(files[2:]))], "have one name: a"),
                            ([Sample("", (files[0],))], "has no name"), ([Sample("a", tuple(files[:2])), Sample("b", (files[2],))], "cannot be analysed together"),
                            ([Sample("a", (files[0],), control=True)], "only negative controls")):
            with self.subTest(said=said), self.assertRaisesRegex(GenusError, said):
                sample_table.checked(wrong)


class WordsTests(unittest.TestCase):
    def test_the_sign_of_a_percentage_is_the_languages_own(self):
        text = Text("a species only if a sequence of it is at least {share} the same as the ASV", share=Percent(98.5, 1))
        self.assertEqual((str(text), "98,5\u00a0%" in text.shown("ru"), "98.5%" in text.shown("zh")), ("a species only if a sequence of it is at least 98.5% the same as the ASV", True, True))

    def test_numbers_and_lists_are_written_as_the_language_writes_them(self):
        self.assertEqual((number(1234567), number(0.1234, 2), number(1234.5, 1, "ru"), number(0.5, 1, "de")), ("1,234,567", "0.12", "1\u00a0234,5", "0,5"))
        text = Text("{a} · {b} · {c} · {d}", a=[1500, "x", Text("{n} more", n=2000)], b=(0.25, 1), c="1500", d=1500)
        self.assertEqual(str(text), "1,500, x, 2,000 more · 0.2 · 1500 · 1,500")
        self.assertEqual(GenusError("{a}", a=1500).shown("ru"), "1\u00a0500")

    def test_a_field_may_have_the_name_of_what_the_translation_is_called_with(self):
        self.assertEqual(str(Text("{code} {text} {language}", code=1, text="b", language="c")), "1 b c")


RANKS_SHOWN = ("phylum", "class", "order", "family", "genus")


class ReportTests(unittest.TestCase):
    def page(self, pair: str = "V3-V4", **changes):
        settings = Settings(PAIRS[pair])
        counts = {"reads": 100, "primers": 100, "merged": 100, "good": 100, "region": 100, "asvs": 60, "kept": 60, **{key: 0 for key, _ in tables.left(settings)}, "chimeras": 40}
        data = {"name": "<b>bees</b> & </script>", "paired": True, "gene": settings.gene, "region": bool(settings.region), "parts": report.parts(settings), "subtitle": "x", "samples": [
            {"label": f"s{number} <i>", "group": "g", "control": 0, "counts": counts, "curve": [[10, 1.0]], "alpha": None} for number in range(2)],
            "groups": ["g"], "asv_count": 1, "genera": 1, "ranks": {rank: [("Bacillus", "Bacteria; Bacillus", [60, 60])] for rank in RANKS_SHOWN},
            "notes": [Text("There is no negative control among the samples: what came from the reagents or the air cannot be told from what was in the samples")],
            "krona": True, "compared": [], "depth": 0, "draws": 100, "beta": None, "tests": {}, "controls": None,
            "asvs": [("ASV1", "Bacillus", "Bacteria; Bacillus", "genus", None, 120, 2, None)], "how": [(Text("Reference"), "SILVA")], "cite": [], **changes}
        return data

    def test_what_has_no_name_and_what_is_unsure_are_said_in_the_language(self):
        rows = [(tables.without("genus", "Lactobacillaceae"), "Bacteria; Lactobacillaceae", [60, 60])]
        page = report.page(self.page(ranks={rank: rows for rank in RANKS_SHOWN}, asvs=[
            ("ASV1", "Bacillati", "Bacteria; Bacillati", "kingdom", ("phylum", "Bacillota--other", 0.756), 120, 2, None), ("ASV2", "", "", "", None, 1, 1, None)]), "ru")
        numbers = json.loads(re.search(r'id="numbers">(.*?)</script>', page, re.S)[1])
        self.assertEqual(numbers["ranks"]["genus"][0]["name"], "Lactobacillaceae, \u0440\u043e\u0434 \u043d\u0435\u0438\u0437\u0432\u0435\u0441\u0442\u0435\u043d")
        self.assertRegex(page, r"\(kingdom\)</td><td class=\"t\">[^<]*\(phylum\): Bacillota--other \(0,76\)</td>")
        self.assertNotIn("SILVA adds --other", page)
        self.assertEqual(report.page(self.page()).count("SILVA adds --other"), 0)       # only where such a name is in the chart
        named = {rank: [("Bacillus--other", "Bacteria; Bacillus--other", [60, 60])] for rank in RANKS_SHOWN}
        self.assertEqual(report.page(self.page(ranks=named)).count("SILVA adds --other"), 1)

    def test_the_page_is_whole_in_every_language_and_keeps_names_as_text(self):
        from metapool.gui.i18n import LANGUAGES
        for language in LANGUAGES:
            with self.subTest(language=language):
                page = report.page(self.page(), language)
                self.assertIn(f'lang="{language}"', page[:300])
                self.assertNotIn("<b>bees</b>", page)
                self.assertNotIn("s0 <i>", page)
                self.assertEqual(page.count("</script>"), page.count("<script"))
                self.assertNotRegex(page, r"https?://(?!doi\.org|www\.w3\.org)[^\"<]*\.(js|css|woff)")      # nothing from the internet

    def test_each_gene_has_its_own_page(self):
        title = {gene: GENES[gene].title.shown("en") for gene in GENES}
        for pair, gene in (("V3-V4", "16S"), ("18S-V4", "18S"), ("ITS3-ITS4", "ITS"), ("BITS-B58S3", "ITS")):
            settings = Settings(PAIRS[pair])
            ranks = tables.table_ranks(({"16S": RANKS, "18S": PR2_RANKS}.get(gene) or OtherGenesTests.ITS).values(), settings)
            page = report.page(self.page(pair, ranks={rank: [("X", "Y; X", [60, 60])] for rank in ranks}, asvs=[
                ("ASV1", "X", "Y; X", "genus", ("species", "X z", 0.7), 120, 2, (98.5, "X z", 1) if gene == "ITS" else None),
                ("ASV2", "X", "Y; X", "genus", None, 60, 1, (99.0, "X <w>", 3) if gene == "ITS" else None)]))
            numbers = json.loads(re.search(r'id="numbers">(.*?)</script>', page, re.S)[1])
            with self.subTest(pair=pair):
                self.assertEqual([one for one in title.values() if one in page], [title[gene]])
                self.assertEqual((numbers["rank"], list(numbers["titles"])), ("genus", list(ranks)))
                self.assertEqual("species" in ranks, gene == "ITS")
                self.assertEqual([("with the ITS region" in page), ("ITSx. Methods" in page), "no ITS region" in [part["name"] for part in numbers["parts"]]],
                                 [pair == "ITS3-ITS4"] * 3)
                self.assertEqual([said in page for said in ("X z (98.50%)<", "X &lt;w&gt; (99.00%); species as near: 3<")], [gene == "ITS"] * 2)
                self.assertEqual(all(limit.shown("en") in html.unescape(page) for limit in GENES[gene].limits), True)
                self.assertEqual({key for part in numbers["parts"] for key in part["keys"]}, {"kept", *(key for key, _ in tables.left(settings))})

    def test_controls_in_which_nothing_was_found(self):
        told = "No ASV has a read in the controls"
        self.assertIn(told, report.page(self.page(controls={"labels": ["water"], "rows": []})))
        self.assertNotIn(told, report.page(self.page(controls={"labels": ["water"], "rows": [("ASV1", "Bacillus", [3], 2, (5, 100), False)]})))

    def test_the_script_has_every_word_it_says(self):
        """The script translates by the table that Python puts into the page: a word that is not there stays English."""
        said = set(re.findall(r'\bsay\("([^"]+)"', report.SCRIPT))
        for choice in re.findall(r"\bsay\(\{([^}]*)\}\[", report.SCRIPT):
            said |= set(re.findall(r':\s*"([^"]+)"', choice))
        self.assertGreater(len(said), 5)
        self.assertEqual(said - set(report.SCRIPT_TEXTS), set())
        self.assertEqual(set(report.SCRIPT_TEXTS) - said, {*report.PART_TITLES, *report.ONE_FILE.values(), *report.RANK_TITLES.values(), *report.METRICS.values()})
        self.assertLessEqual({*RANKS.values(), *PR2_RANKS.values()}, set(report.RANK_TITLES))

    def test_reads_in_one_file_leave_for_their_length_too_and_the_page_says_so(self):
        parts = {paired: [part["name"] for part in json.loads(re.search(r'id="numbers">(.*?)</script>', report.page(self.page(paired=paired)), re.S)[1])["parts"]]
                 for paired in (True, False)}
        self.assertEqual({(one, two) for one, two in zip(parts[True], parts[False]) if one != two}, {("too many errors", "too many errors or another length")})

    def test_a_small_p_is_not_shown_as_nothing(self):
        found = {"groups": {"a": 9, "b": 9}, "samples": 18, "f": 80.0, "r2": 0.8, "p": 0.00004, "permutations": 48620, "exact": True, "least": 0.00004}
        beta = {name: {"places": [[0.0, 0.0]] * 2, "shares": [1.0], "distances": [[0.0] * 2] * 2} for name in report.METRICS}
        page = report.page(self.page(compared=[0, 1], beta=beta, tests={"jaccard": found}, samples=[
            {**one, "alpha": dict.fromkeys(("observed", "shannon", "simpson", "evenness"), 1.0)} for one in self.page()["samples"]], depth=60))
        self.assertIn("p = 0.00004.", page)
        self.assertIn("cannot be below 0.00004", page)


class CommandLineTests(unittest.TestCase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.dict(os.environ, {}, clear=False):
            code = cli.main([str(value) for value in argv])
        return code, out.getvalue(), err.getvalue()

    def test_a_refusal_is_one_line_and_an_event_for_the_window(self):
        folder = in_folder(self)
        reads = folder / "a.fq"
        reads.write_text("@r\nACGT\n+\nFFFF\n")
        line = ["check", "-1", reads, "--reference", "silva", "--pair", "V3-V4"]
        code, out, err = self.run_cli("--runtime", folder, "--json-progress", *line)
        self.assertEqual((code, json.loads(out)), (2, {"event": "refused", "message": "There is no reference silva. Prepare one first"}))
        self.assertEqual(err, "MetaGenus: There is no reference silva. Prepare one first\n")
        code, out, err = self.run_cli("--runtime", folder, "--language", "ru", *line)
        self.assertEqual((code, out), (2, ""))
        self.assertNotIn("There is no reference", err)
        self.assertEqual(self.run_cli("--runtime", folder, "check", "--reference", "x", "--pair", "V9", "-1", reads)[0], 2)

    def test_references_and_primers_are_listed(self):
        folder = in_folder(self)
        self.assertEqual(self.run_cli("--runtime", folder, "references", "--json")[:2], (0, "[]\n"))
        self.assertIn("prepare-reference", self.run_cli("--runtime", folder, "references")[1])
        self.assertEqual([line.split("\t")[0] for line in self.run_cli("primers")[1].splitlines()], list(PAIRS))

    def test_samples_from_their_files(self):
        args = cli.parser().parse_args(["check", "--reference", "x", "--pair", "V4", "-1", "d/a_S1_L001_R1_001.fastq.gz", "-1", "d/b_1.fq", "-2",
                                        "d/a_S1_L001_R2_001.fastq.gz", "-2", "d/b_2.fq"])
        with mock.patch.object(sample_table, "checked", side_effect=lambda found: found):
            found = cli.read_samples(args)
        self.assertEqual([len(one.files) for one in found], [2, 2])
        self.assertEqual(found[1].label, "b")
        args.mates.pop()
        with self.assertRaisesRegex(cli.Refused, "Every -1 needs its -2"):
            cli.read_samples(args)

    def test_a_number_of_threads_that_no_program_takes_is_refused_at_once(self):
        for wrong in ("0", "-3", "many"):
            with self.subTest(wrong), self.assertRaises(SystemExit) as left, contextlib.redirect_stderr(io.StringIO()) as said:
                cli.main(["check", "-1", "a.fq", "--reference", "x", "--pair", "V4", "--threads", wrong])
            self.assertEqual(left.exception.code, 2)
            self.assertIn("--threads", said.getvalue())

    def test_the_users_own_primers_beside_known_ones(self):
        args = cli.parser().parse_args(["cut-reference", "--reference", "x", "--pair", "V4", "--pair", "custom", "--forward", "ACGTACGTACGT", "--reverse",
                                        "TTTTACGTACGT", "--shortest", "100", "--longest", "200"])
        self.assertEqual([(pair := cli.chosen_pair(args, key, "16S")).key + pair.gene for key in args.pair], ["V416S", "custom16S"])
        self.assertEqual([cli.chosen_pair(args, key, "18S").gene for key in args.pair], ["16S", "18S"])      # of which the reference is

    def test_the_users_own_primers_of_the_its(self):
        line = ["check", "--reference", "x", "-1", "a.fq", "--pair", "custom", "--forward", "ACCTGCGGARGGATC", "--reverse", "GAGATCCRTTGYTRAAAGTT", "--shortest", "50",
                "--longest", "650"]
        with self.assertRaisesRegex(GenusError, "need the region between them"):
            cli.chosen_pair(cli.parser().parse_args(line), "custom", "ITS")
        for more, beside in (([], "ITS1"), (["--at-the-ends"], "")):
            pair = cli.chosen_pair(cli.parser().parse_args([*line, "--region", "ITS1", *more]), "custom", "ITS")
            self.assertEqual((pair.gene, pair.region, pair.beside), ("ITS", "ITS1", beside))

    def test_a_cut_that_is_there_is_refused_in_words(self):
        """With two cuts of these letters there was no name left for a third, and the command ended with a trace."""
        letters = {"forward": "ACGTACGTACGT", "reverse": "TTTTACGTACGT"}
        files = {"whole": {}, "ACGTACGTACGT-TTTTACGTACGT": {**letters, "shortest": 50, "longest": 90},
                 "ACGTACGTACGT-TTTTACGTACGT-100-200": {**letters, "shortest": 100, "longest": 200}}
        args = cli.parser().parse_args(["cut-reference", "--reference", "x", "--pair", "custom", "--forward", letters["forward"], "--reverse",
                                        letters["reverse"], "--shortest", "100", "--longest", "200"])
        refused = GenusError("The reference {name} is cut for these primers already", name="x")
        manifest = {"gene": "16S", "files": files}
        with mock.patch.object(cli, "one_reference", return_value=(Path("x"), manifest)), mock.patch.object(cli, "programs"), \
                mock.patch.object(cli.reference, "load", return_value=manifest), \
                mock.patch.object(cli.reference, "add_cut", side_effect=refused), self.assertRaisesRegex(GenusError, "cut for these primers already"):
            cli.command_cut(args)

    def test_a_step_is_said_once_without_the_window(self):
        args = cli.parser().parse_args(["info"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            for share in (0.0, 0.5, None):
                cli.emit(args, "step", Text("Comparing the samples…"), share=share)
        self.assertEqual(out.getvalue(), "Comparing the samples…\n")

    def test_closing_standard_input_stops(self):
        self.addCleanup(cli.STOP.clear)
        with mock.patch.object(cli.os, "read", side_effect=[b"x", b""]):
            cli.watch_stdin()
        with self.assertRaisesRegex(ProcessCancelled, "Stopped as requested"):
            cli.check_stop()


if __name__ == "__main__":
    unittest.main()
