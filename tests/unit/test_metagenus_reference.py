"""MetaGenus's references: how the databases write their names, and what is refused rather than guessed."""
from concurrent.futures import ThreadPoolExecutor
import gzip
import json
from pathlib import Path
import tempfile
import unittest

from metapool.genus import primers, reference
from metapool.genus.words import GenusError

SILVA_144 = ["HG374866.9.1343 Bacteria;Pseudomonadati;Pseudomonadota;Gammaproteobacteria;Pseudomonadales;Pseudomonadaceae;Pseudomonas;Rhizoctonia solani",
             "AB000001.1.1500 Archaea;Methanobacteriati;Methanobacteriota;Methanobacteria;Methanobacteriales;Methanobacteriaceae;Methanobrevibacter;uncultured archaeon",
             "EF000002.1.1700 Eukaryota;Opisthokonta;Metazoa;Arthropoda;Insecta;Apis mellifera"]
SILVA_138 = ["AB001445.1.1538 Bacteria;Proteobacteria;Gammaproteobacteria;Pseudomonadales;Pseudomonadaceae;Pseudomonas;Pseudomonas amygdali pv. morsprunorum",
             "CP000003.1.1500 Bacteria;Firmicutes;Bacilli;Lactobacillales;uncultured organism"]
GTDB = "RS_GCF_000006765.1~NC_002516.2 d__Bacteria;p__Pseudomonadota;c__Gammaproteobacteria;o__Pseudomonadales;f__Pseudomonadaceae;g__Pseudomonas;s__Pseudomonas aeruginosa [locus_tag=NC_002516.2] [location=722096..723631] [ssu_len=1536]"


class Ran:
    """The runner the packages are run with, in the place of Programs: `answers` maps a step to what it does in the folder."""

    def __init__(self, **answers):
        self.answers, self.asked, self.packages = answers, [], {"vsearch": {"version": "2.33.0"}}

    def __call__(self, step, folder, program, *argv, sample=None, failed=None):
        self.asked.append((step, program, [str(value) for value in argv]))
        self.answers[step.replace(" ", "_")](folder, [str(value) for value in argv])
        return {"command": " ".join([program, *map(str, argv)]), "seconds": 0.1, "peak_mb": 50}


class HeaderTests(unittest.TestCase):
    def test_silva_144_has_a_kingdom_and_its_last_field_is_no_rank(self):
        form = reference.recognise(SILVA_144)
        self.assertEqual((str(form.name), form.fields), ("SILVA, since release 144", "dkpcofg-"))
        self.assertEqual(form.read(SILVA_144[0]), ("HG374866.9.1343", "d:Bacteria,k:Pseudomonadati,p:Pseudomonadota,c:Gammaproteobacteria,"
                                                   "o:Pseudomonadales,f:Pseudomonadaceae,g:Pseudomonas"))
        self.assertEqual(form.read(SILVA_144[2]), ("EF000002.1.1700", "d:Eukaryota"))

    def test_silva_before_144_has_no_kingdom_and_may_end_at_any_rank(self):
        form = reference.recognise(SILVA_138)
        self.assertEqual((str(form.name), form.fields), ("SILVA, before release 144", "dpcofg-"))
        self.assertEqual(form.read(SILVA_138[0])[1], "d:Bacteria,p:Proteobacteria,c:Gammaproteobacteria,o:Pseudomonadales,f:Pseudomonadaceae,g:Pseudomonas")
        self.assertEqual(form.read(SILVA_138[1])[1], "d:Bacteria,p:Firmicutes,c:Bacilli,o:Lactobacillales")

    def test_a_header_of_silva_144_with_a_missing_field_is_refused_and_shown(self):
        form = reference.recognise(SILVA_144)
        wrong = "XX000009.1.1400 Bacteria;Pseudomonadota;Gammaproteobacteria;Pseudomonadales;Pseudomonadaceae;Pseudomonas;Pseudomonas sp."
        with self.assertRaisesRegex(GenusError, "XX000009.1.1400 Bacteria;Pseudomonadota"):
            form.read(wrong)

    def test_marked_ranks_in_the_header_and_in_a_table(self):
        self.assertEqual(reference.recognise([GTDB]).read(GTDB), (
            "RS_GCF_000006765.1~NC_002516.2", "d:Bacteria,p:Pseudomonadota,c:Gammaproteobacteria,o:Pseudomonadales,f:Pseudomonadaceae,g:Pseudomonas,"
            "s:Pseudomonas aeruginosa"))
        table = {"G000006925": "d__Bacteria; p__Pseudomonadota; c__Gammaproteobacteria; o__; f__; g__; s__", "old": "k__Bacteria;p__Firmicutes"}
        form = reference.recognise(["G000006925", "old"], table)
        self.assertEqual(form.read("G000006925"), ("G000006925", "d:Bacteria,p:Pseudomonadota,c:Gammaproteobacteria"))
        self.assertEqual(form.read("old")[1], "d:Bacteria,p:Firmicutes")
        with self.assertRaisesRegex(GenusError, "no line for the sequence G9"):
            form.read("G9")

    def test_sintax_s_own_form(self):
        header = "X80725;tax=d:Bacteria,p:Pseudomonadota,g:Escherichia/Shigella;size=3;"
        self.assertEqual(reference.recognise([header]).read(header), ("X80725", "d:Bacteria,p:Pseudomonadota,g:Escherichia/Shigella"))

    def test_an_unknown_form_is_refused_with_its_header_and_read_when_its_fields_are_named(self):
        header = "S000001 Bacteria;x17;Bacillota;Bacilli;Lactobacillus"
        with self.assertRaisesRegex(GenusError, "S000001 Bacteria;x17"):
            reference.recognise([header])
        self.assertEqual(reference.recognise([header], fields="d-pcg").read(header)[1], "d:Bacteria,p:Bacillota,c:Bacilli,g:Lactobacillus")
        with self.assertRaises(GenusError):
            reference.recognise([header], fields="d-pcg").read("S000002 Bacteria;x17;Bacillota")
        for wrong in ("pcg", "dgc", "dd", "d?", "dpz"):
            with self.subTest(fields=wrong), self.assertRaisesRegex(GenusError, "order of the ranks"):
                reference.recognise([header], fields=wrong)

    def test_every_spelling_of_no_name_is_left_out(self):
        filler = ["Incertae Sedis", "Incertae Sedis?", "Incertae-Sedis", "uncultured", "uncultured bacterium", "unidentified", "metagenome",
                  "Ambiguous_taxa", "Unassigned", "unknown", "unclassified Bacilli"]
        header = "Q{} d__Bacteria;p__Bacillota;c__Bacilli;o__Lactobacillales;f__{}"
        form = reference.recognise([header.format(0, "x")])
        for number, name in enumerate(filler):
            with self.subTest(name=name):
                self.assertEqual(form.read(header.format(number, name))[1], "d:Bacteria,p:Bacillota,c:Bacilli,o:Lactobacillales")
        self.assertEqual(set(form.fillers), set(filler))
        # names that only look so stay
        for name in ("Bifidobacterium--other", "Unknown Family XI extra words", "Candidatus Nardonella", "Chloroplast"):
            with self.subTest(name=name):
                self.assertTrue(form.read(header.format("n", name))[1].endswith("f:" + name))

    def test_characters_sintax_cannot_have_are_changed_and_never_join_two_names(self):
        header = "Q1 d__Bacteria;p__Bacillota;g__{}"
        form = reference.recognise([header.format("x")])
        self.assertTrue(form.read(header.format("Clostridium, group"))[1].endswith("g:Clostridium  group"))
        self.assertEqual({clean: name for clean, name in form.renamed.items() if clean[1:] != name}, {"gClostridium  group": "Clostridium, group"})
        with self.assertRaisesRegex(RuntimeError, "would become one"):
            form.read(header.format("Clostridium  group"))

    def test_ranks_out_of_order_or_without_a_domain_are_refused(self):
        form = reference.recognise(["Q1 d__Bacteria;p__Bacillota"])
        for wrong in ("Q2 d__Bacteria;c__Bacilli;p__Bacillota", "Q3 p__Bacillota;c__Bacilli", "Q4 d__Bacteria;x__Bacilli", "Q5", "Q6 d__uncultured"):
            with self.subTest(header=wrong), self.assertRaises(GenusError):
                form.read(wrong)

    def test_the_table_of_names_may_have_a_line_of_titles(self):
        with tempfile.TemporaryDirectory() as temp:
            table = Path(temp) / "names.tsv.gz"
            table.write_bytes(gzip.compress(b"Feature ID\tTaxon\r\nA1\td__Bacteria; p__Bacillota\r\nA2\td__Archaea\r\n"))
            self.assertEqual(reference.read_table(table), {"A1": "d__Bacteria; p__Bacillota", "A2": "d__Archaea"})
            table.write_bytes(b"A1 d__Bacteria\n")
            with self.assertRaisesRegex(GenusError, "no tab in line 1"):
                reference.read_table(table)
            table.write_bytes(b"A1\td__Bacteria;p__One\nA2\td__Archaea\nA1\td__Bacteria;p__Two\n")
            with self.assertRaisesRegex(GenusError, "gives A1 two lineages; line 3"):
                reference.read_table(table)
            table.write_bytes(b"A1\td__Bacteria;p__One\nA1\td__Bacteria;p__One\n")     # the same twice is no conflict
            self.assertEqual(reference.read_table(table), {"A1": "d__Bacteria;p__One"})


class ConversionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def converted(self, text: bytes, headers=SILVA_144):
        source, target = self.folder / "source.fasta", self.folder / "whole.fa.gz"
        source.write_bytes(text)
        target.unlink(missing_ok=True)
        counts = reference.convert(source, reference.recognise(headers), target, 2, lambda: None, lambda share: None)
        return gzip.decompress(target.read_bytes()), counts

    def test_rna_in_several_lines_becomes_dna_in_one(self):
        first, second = SILVA_144[0].encode(), SILVA_144[2].encode()
        text, counts = self.converted(b">%s\nacgu\r\nNNRYU\n>%s\nUUUU\n" % (first, second))
        self.assertEqual(text, b">HG374866.9.1343;tax=d:Bacteria,k:Pseudomonadati,p:Pseudomonadota,c:Gammaproteobacteria,o:Pseudomonadales,"
                               b"f:Pseudomonadaceae,g:Pseudomonas;\nACGTNNRYT\n>EF000002.1.1700;tax=d:Eukaryota;\nTTTT\n")
        self.assertEqual((counts["sequences"], counts["letters"], counts["domains"]), (2, 13, {"Bacteria": 1, "Eukaryota": 1}))
        self.assertEqual((counts["named"]["genus"], counts["different_names"]["genus"], counts["length"]), (1, 1, {"shortest": 4, "middle": 4, "longest": 9}))

    def test_an_aligned_an_empty_and_a_doubled_sequence_are_refused(self):
        header = SILVA_144[0].encode()
        for letters in (b"AC--GU", b"", b"ACGT\n>%s\nACGT" % header, b"ACG*"):
            with self.subTest(letters=letters), self.assertRaisesRegex(GenusError, "HG374866.9.1343"):
                self.converted(b">%s\n%s\n" % (header, letters))

    def test_records_do_not_depend_on_where_the_blocks_end(self):
        records = [(b"s%d x>y" % number, b"ACGT" * number + b"\n" + b"GG") for number in range(1, 60)]
        path = self.folder / "many.fa"
        path.write_bytes(b"".join(b">%s\n%s\n" % record for record in records))
        whole, block = [one for part in reference.records(path) for one in part], reference.BLOCK
        self.addCleanup(setattr, reference, "BLOCK", block)
        for reference.BLOCK in (1, 7, 64, 1000):
            self.assertEqual([one for part in reference.records(path) for one in part], whole)
        self.assertEqual([(header, letters.strip()) for header, letters in whole], records)

    def test_what_is_no_fasta_is_refused(self):
        path = self.folder / "reads.fastq"
        path.write_bytes(b"@r1\nACGT\n+\nFFFF\n")
        with self.assertRaisesRegex(GenusError, "reads.fastq is not a FASTA file"):
            list(reference.records(path))

    def test_a_download_that_broke_off_is_said(self):
        path, whole = self.folder / "broken.fa.gz", gzip.compress(b">a\td__Bacteria\n" + bytes(range(65, 91)) * 4000 + b"\n")
        spoiled = whole[:len(whole) // 2] + bytes(9) + whole[len(whole) // 2 + 9:]
        sequences, table = lambda: list(reference.records(path)), lambda: reference.read_table(path)
        for data, read in ((whole[:-9], sequences), (whole[:len(whole) // 2], sequences), (spoiled, sequences), (whole[:-9], table)):
            path.write_bytes(data)
            with self.assertRaisesRegex(GenusError, "broken.fa.gz is damaged or was not downloaded to the end"):
                read()

    def test_the_same_blocks_packed_in_any_number_of_threads_give_the_same_bytes(self):
        made = []
        for threads in (1, 3):
            path = self.folder / f"{threads}.gz"
            reference.packed(iter([b"ACGT" * 5000, b"", b"TTTT" * 100] * 4), path, threads)
            made.append(path.read_bytes())
        self.assertEqual(made[0], made[1])
        self.assertEqual(gzip.decompress(made[0]), (b"ACGT" * 5000 + b"TTTT" * 100) * 4)


class PackageTests(unittest.TestCase):
    ABOUT = {"name": "SILVA", "version": "144", "source": "https://www.arb-silva.de", "licence": "CC BY 4.0"}

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.source = self.folder / "SILVA_144_SSURef_NR99_tax_silva_trunc.fasta"
        self.source.write_text("".join(f">{header}\nACGUACGUACGU\n" for header in SILVA_144), encoding="ascii")
        self.references = self.folder / "references"

        def cut(folder, argv):
            (folder / argv[argv.index("-o") + 1]).write_text(
                ">HG374866.9.1343;tax=d:Bacteria,p:Pseudomonadota,g:Pseudomonas;\nGTAC\n", encoding="ascii")

        def tried(folder, argv):
            (folder / argv[argv.index("--tabbedout") + 1]).write_text(
                "HG374866.9.1343;tax=d:Bacteria,p:Pseudomonadota,g:Pseudomonas;\td:Bacteria(1.00)\t+\td:Bacteria,p:Pseudomonadota,g:Pseudomonas\n", encoding="ascii")
        self.programs = Ran(cut_the_reference=cut, try_the_reference=tried)

    def test_a_reference_appears_whole_with_what_it_is_made_of(self):
        target = reference.prepare(self.programs, self.source, self.references, "silva-144", self.ABOUT, [primers.PAIRS["V4"], primers.PAIRS["V4-2011"]])
        manifest = reference.load(target)
        self.assertEqual(sorted(path.name for path in target.iterdir()), ["V4.fa.gz", "reference.json", "whole.fa.gz"])
        self.assertEqual([one[0] for one in self.programs.asked], ["cut the reference", "try the reference"])      # one region, cut once
        self.assertEqual(manifest["files"]["V4"]["tried"]["own_genus"], 1)
        self.assertEqual(manifest["input"][0]["file"], self.source.name)
        self.assertEqual([one["id"] for one in reference.listed(self.references)], ["silva-144"])
        for name in ("whole", "V4"):
            self.assertTrue(reference.verify(target, manifest, name).is_file())
        with self.assertRaisesRegex(GenusError, "silva-144 already"):
            reference.prepare(self.programs, self.source, self.references, "silva-144", self.ABOUT, [])

    def test_a_hole_in_an_archive_is_a_damaged_download_and_not_a_strange_letter(self):
        """Stored without packing the changed bytes come out as they are, and only the sum at the archive's end tells. The hole lies
        behind the headers that are looked at first, and before the end is read."""
        self.addCleanup(setattr, reference, "BLOCK", reference.BLOCK)
        reference.BLOCK = 4096
        header, table = SILVA_144[0], self.folder / "names.tsv"
        text = "".join(f">{header.replace('HG374866', f'AB{number:06}')}\nACGUACGUACGU\n" for number in range(3200)).encode("ascii")
        names = b"Feature ID\tTaxon\nHG374866.9.1343\td__Bacteria; p__Pseudomonadota\n"

        def hole(data, place, after):
            start = data.index(place) + after
            return data[:start] + bytes(6) + data[start + 6:]

        def refused(said, **more):
            with self.subTest(said=said), self.assertRaisesRegex(GenusError, said):
                reference.prepare(self.programs, self.source, self.references, "x", self.ABOUT, [], **more)
        for after, said in ((header.index("Bacteria"), "is not written as"), (len(header) + 3, "AB003100.9.1343 is empty")):
            self.source.write_bytes(hole(text, b"AB003100", after))
            refused(said)
            self.source.write_bytes(gzip.compress(hole(text, b"AB003100", after)))      # the archive is in order, the database is not
            refused(said)
            self.source.write_bytes(hole(gzip.compress(text, 0), b"AB003100", after))
            refused("fasta is damaged or was not downloaded to the end")
        self.source.write_bytes(b">HG374866.9.1343\nACGU\n")
        for packed, said in ((hole(names, b"1343", 2), "names.tsv has no tab in line 2"),
                             (hole(gzip.compress(names, 0), b"1343", 2), "names.tsv is damaged or was not downloaded")):
            table.write_bytes(packed)
            refused(said, table=table)
        self.assertEqual([path.name for path in self.references.iterdir()], [".lock"])

    def test_a_failure_leaves_nothing(self):
        def fail(folder, argv):
            raise RuntimeError("cutadapt failed")
        with self.assertRaisesRegex(RuntimeError, "cutadapt failed"):
            reference.prepare(Ran(cut_the_reference=fail), self.source, self.references, "silva-144", self.ABOUT, [primers.PAIRS["V4"]])
        self.assertEqual([path.name for path in self.references.iterdir()], [".lock"])

    def test_one_at_a_time_and_what_a_killed_one_left_is_deleted(self):
        target = reference.prepare(self.programs, self.source, self.references, "silva-144", self.ABOUT, [])
        for left in (self.references / ".new.preparing-0a1b2c3d", target / ".cutting-0a1b2c3d"):
            left.mkdir()
            (left / "whole.fa.gz").touch()
        said = "Another reference is being prepared or cut just now"

        def meanwhile(folder, argv):
            with self.assertRaisesRegex(GenusError, said):
                reference.prepare(self.programs, self.source, self.references, "second", self.ABOUT, [])
            with self.assertRaisesRegex(GenusError, said):
                reference.add_cut(self.programs, target, primers.PAIRS["V3-V4"])
            cut(folder, argv)
        cut = self.programs.answers["cut_the_reference"]
        self.programs.answers["cut_the_reference"] = meanwhile
        reference.add_cut(self.programs, target, primers.PAIRS["V4"])
        self.assertEqual(sorted(path.name for path in self.references.iterdir()), [".lock", "silva-144"])
        self.assertEqual(sorted(path.name for path in target.iterdir()), ["V4.fa.gz", "reference.json", "whole.fa.gz"])

    def test_names_that_do_not_come_back_are_refused(self):
        def another(folder, argv):
            (folder / argv[argv.index("--tabbedout") + 1]).write_text("x;tax=d:Bacteria,g:Pseudomonas;\t\t+\td:Bacteria,g:Bacillus\n", encoding="ascii")
        self.programs.answers["try_the_reference"] = another
        with self.assertRaisesRegex(GenusError, "of 1 sequences of the reference 1 got another genus"):
            reference.prepare(self.programs, self.source, self.references, "silva-144", self.ABOUT, [primers.PAIRS["V4"]])
        self.assertEqual([path.name for path in self.references.iterdir()], [".lock"])

    def test_a_genus_of_one_name_under_another_family_is_not_its_own(self):
        """Two families can hold a genus of one name; a rank SINTAX does not name says nothing either way."""
        rows = {"own": "x;tax=d:Bacteria,f:One,g:Shared;\t\t+\td:Bacteria,f:One,g:Shared\n",
                "shorter answer": "x;tax=d:Bacteria,f:One,g:Shared;\t\t+\td:Bacteria,g:Shared\n",
                "another family": "x;tax=d:Bacteria,f:One,g:Shared;\t\t+\td:Bacteria,f:Two,g:Shared\n",
                "no genus": "x;tax=d:Bacteria,f:One,g:Shared;\t\t+\td:Bacteria,f:One\n"}
        for case, row in rows.items():
            with self.subTest(case=case):
                self.programs.answers["try_the_reference"] = lambda folder, argv, row=row: (
                    (folder / argv[argv.index("--tabbedout") + 1]).write_text(row, encoding="ascii"))
                name = case.replace(" ", "-")
                if case == "another family":
                    with self.assertRaisesRegex(GenusError, "got another genus"):
                        reference.prepare(self.programs, self.source, self.references, name, self.ABOUT, [primers.PAIRS["V4"]])
                    continue
                reference.prepare(self.programs, self.source, self.references, name, self.ABOUT, [primers.PAIRS["V4"]])
                manifest = json.loads((self.references / name / "reference.json").read_text("utf-8"))
                tried = manifest["files"]["V4"]["tried"]
                self.assertEqual((tried["own_genus"], tried["no_genus"]), (0, 1) if case == "no genus" else (1, 0))

    def test_a_cut_without_a_sequence_and_a_reference_without_a_licence_are_refused(self):
        self.programs.answers["cut_the_reference"] = lambda folder, argv: (folder / argv[argv.index("-o") + 1]).write_text("")
        with self.assertRaisesRegex(GenusError, "No sequence of the database has both primers"):
            reference.prepare(self.programs, self.source, self.references, "silva-144", self.ABOUT, [primers.PAIRS["V4"]])
        with self.assertRaisesRegex(GenusError, "licence"):
            reference.prepare(self.programs, self.source, self.references, "silva-144", {**self.ABOUT, "licence": " "}, [])
        for name in ("", "../x", "база", "a b", "x" * 65):
            with self.subTest(name=name), self.assertRaisesRegex(GenusError, "short name"):
                reference.prepare(self.programs, self.source, self.references, name, self.ABOUT, [])

    def test_a_ready_reference_is_cut_for_more_primers(self):
        target = reference.prepare(self.programs, self.source, self.references, "silva-144", self.ABOUT, [])
        own = primers.pair(primers.CUSTOM, "ACGTACGTACGT", "TTTTACGTACGT", 100, 300)
        self.assertEqual(reference.used(reference.load(target), own), "whole")
        reference.add_cut(self.programs, target, own)
        reference.add_cut(self.programs, target, primers.PAIRS["V3-V4"])
        manifest = reference.load(target)
        self.assertEqual(sorted(manifest["files"]), ["ACGTACGTACGT-TTTTACGTACGT", "V3-V4", "whole"])
        self.assertEqual(reference.used(manifest, own), "ACGTACGTACGT-TTTTACGTACGT")
        self.assertEqual(reference.used(manifest, primers.PAIRS["V4"]), "whole")
        self.assertEqual(sorted(path.name for path in target.iterdir()), ["ACGTACGTACGT-TTTTACGTACGT.fa.gz", "V3-V4.fa.gz", "reference.json", "whole.fa.gz"])
        with self.assertRaisesRegex(GenusError, "cut for these primers already"):
            reference.add_cut(self.programs, target, own)

    def test_a_cut_serves_the_primers_and_the_lengths_it_was_made_for(self):
        """A reference prepared with primers of the user's own had a cut called «custom», and it was taken for every other
        pair of their own as well: names from another part of the gene, without a word."""
        def own(forward, reverse="TTTTACGTACGT", shortest=100, longest=300):
            return primers.pair(primers.CUSTOM, forward, reverse, shortest, longest)
        first, second = own("ACGTACGTACGT"), own("GGGGACGTACGT")
        target = reference.prepare(self.programs, self.source, self.references, "own", self.ABOUT, [first, primers.PAIRS["V4"], first])
        manifest = reference.load(target)
        self.assertEqual(sorted(manifest["files"]), ["ACGTACGTACGT-TTTTACGTACGT", "V4", "whole"])
        self.assertEqual(reference.used(manifest, first), "ACGTACGTACGT-TTTTACGTACGT")
        self.assertEqual(reference.used(manifest, second), "whole")
        reference.add_cut(self.programs, target, second)                    # and it can be cut for them
        manifest = reference.load(target)
        self.assertEqual(reference.used(manifest, second), "GGGGACGTACGT-TTTTACGTACGT")
        # the letters of a known pair are that pair, however they were given
        v4 = primers.PAIRS["V4"]
        self.assertEqual(reference.used(manifest, own(v4.forward, v4.reverse, 200, 300)), "V4")
        # a cut holds the sequences of its lengths: it serves an analysis of the same or a narrower range
        self.assertEqual(reference.used(manifest, own("ACGTACGTACGT", shortest=150, longest=250)), "ACGTACGTACGT-TTTTACGTACGT")
        for wider, name in ((own("ACGTACGTACGT", longest=301), "ACGTACGTACGT-TTTTACGTACGT-100-301"),
                            (primers.pair("V4", shortest=190), f"{v4.forward}-{v4.reverse}")):
            self.assertEqual(reference.used(manifest, wider), "whole")
            reference.add_cut(self.programs, target, wider)
            manifest = reference.load(target)
            self.assertEqual(reference.used(manifest, wider), name)
            self.assertTrue(reference.verify(target, manifest, name).is_file())
        self.assertEqual(reference.used(manifest, v4), "V4")
        # an older reference, whose cut is called «custom»
        old = {"files": {"whole": {}, "custom": {"forward": first.forward, "reverse": first.reverse, "shortest": 100, "longest": 300}}}
        self.assertEqual([reference.used(old, pair) for pair in (first, second)], ["custom", "whole"])

    def test_a_damaged_reference_is_told_and_does_not_hide_the_others(self):
        target = reference.prepare(self.programs, self.source, self.references, "silva-144", self.ABOUT, [])
        manifest = reference.load(target)
        data = (target / "whole.fa.gz").read_bytes()
        (target / "whole.fa.gz").write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        with self.assertRaisesRegex(GenusError, "silva-144 is damaged: whole.fa.gz"):
            reference.verify(target, manifest, "whole")
        with self.assertRaisesRegex(GenusError, "is damaged"):
            reference.add_cut(self.programs, target, primers.PAIRS["V4"])
        (self.references / "broken").mkdir()
        (self.references / "broken" / "reference.json").write_text("{", encoding="utf-8")
        (self.references / "later").mkdir()
        (self.references / "later" / "reference.json").write_text(json.dumps({**manifest, "schema_version": 2}), encoding="utf-8")
        (self.references / ".x.preparing-1").mkdir()
        self.assertEqual([one["id"] for one in reference.listed(self.references)], ["silva-144"])
        self.assertEqual(reference.listed(self.folder / "nothing"), [])

    def test_what_a_file_says_about_itself(self):
        found = reference.suggest(self.source)
        self.assertEqual((found["id"], found["name"], found["version"], found["licence"]), ("silva-144", "SILVA SSU Ref NR 99", "144", "CC BY 4.0"))
        self.assertEqual((found["form"], found["problem"], len(found["headers"])), ("SILVA, since release 144", "", 3))
        other = self.folder / "mine.fa"
        other.write_text(">s1 something else\nACGT\n", encoding="ascii")
        found = reference.suggest(other)
        self.assertEqual((found["form"], "id" in found, found["headers"]), ("", False, ["s1 something else"]))
        self.assertIn("s1 something else", found["problem"])


class CountsTests(unittest.TestCase):
    def test_lengths_and_names_are_counted(self):
        counts = reference.Counts()
        with ThreadPoolExecutor(1):
            for number in range(1, 101):
                counts.add("d:Bacteria,g:A" if number % 2 else "d:Archaea", number)
        self.assertEqual(counts.span((0, 0.005, 0.5, 0.995, 1)), [1, 1, 50, 100, 100])
        found = counts.summary()
        self.assertEqual((found["letters"], found["named"], found["different_names"]), (5050, {"domain": 100, "genus": 50}, {"domain": 2, "genus": 1}))


if __name__ == "__main__":
    unittest.main()
