"""MetaGenus's references: how the databases write their names, and what is refused rather than guessed."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import gzip
import json
from pathlib import Path
import re
import tempfile
import unittest

from metapool.genus import primers, reference
from metapool.genus.words import GenusError

SILVA_144 = ["HG374866.9.1343 Bacteria;Pseudomonadati;Pseudomonadota;Gammaproteobacteria;Pseudomonadales;Pseudomonadaceae;Pseudomonas;Rhizoctonia solani",
             "AB000001.1.1500 Archaea;Methanobacteriati;Methanobacteriota;Methanobacteria;Methanobacteriales;Methanobacteriaceae;Methanobrevibacter;uncultured archaeon",
             "EF000002.1.1700 Eukaryota;Opisthokonta;Metazoa;Arthropoda;Insecta;Apis mellifera"]
SILVA_138 = ["AB001445.1.1538 Bacteria;Proteobacteria;Gammaproteobacteria;Pseudomonadales;Pseudomonadaceae;Pseudomonas;Pseudomonas amygdali pv. morsprunorum",
             "CP000003.1.1500 Bacteria;Firmicutes;Bacilli;Lactobacillales;uncultured organism"]
PR2 = ["AB353770.1.1740_U|18S_rRNA|nucleus|clone_KE|Eukaryota|TSAR|Alveolata|Dinoflagellata|Dinophyceae|Peridiniales|Kryptoperidiniaceae|Unruhdinium|Unruhdinium_kevei",
       "KX000001.1.1400_U|16S_rRNA|plastid||Eukaryota:plas|Archaeplastida:plas|Chlorophyta:plas|Chlorophyta_X:plas|Chlorophyceae:plas|Chlorophyceae_X:plas|"
       "Chlorophyceae_XX:plas|Chlorophyceae_XXX:plas|Chlorophyceae_XXX_sp.:plas",
       "CP000001.1.1500_U|16S_rRNA|||Bacteria|PANNAM|Pseudomonadota|Pseudomonadota_X|Gammaproteobacteria|Enterobacterales|Enterobacteriaceae|Escherichia|Escherichia_coli"]
UNITE_ALL = ["Alternaria_alternata|KP124298|SH1205923.10FU;tax=d:Fungi,p:Ascomycota,c:Dothideomycetes,o:Pleosporales,f:Pleosporaceae,g:Alternaria,s:Alternaria_alternata",
             "Fungi_sp|UDB0001|SH1000001.10FU;tax=d:Fungi,p:Fungi_phy_Incertae_sedis,c:Fungi_cls_Incertae_sedis,g:Fungi_gen_Incertae_sedis,s:Fungi_sp",
             "Quercus_robur|AB12|SH2;tax=d:Viridiplantae,p:Anthophyta,c:Eudicotyledonae,o:Fagales,f:Fagaceae,g:Quercus,s:Quercus_robur",
             "Eukaryota_sp|AB13|SH3;tax=d:Eukaryota_kgd_Incertae_sedis,p:Eukaryota_phy_Incertae_sedis,s:Eukaryota_sp"]
UNITE_GENERAL = ["Claroideoglomus_sp|AM076567|SH1229972.10FU|reps|k__Fungi;p__Glomeromycota;c__Glomeromycetes;o__Entrophosporales;f__Entrophosporaceae;g__Claroideoglomus;"
                 "s__Claroideoglomus_sp"]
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
        with self.assertRaisesRegex(GenusError, "no line for the sequence G9"):
            reference.recognise(["old", "G9"], table)
        # the gene is told by the lines of these very sequences, not by others of the table
        self.assertEqual(reference.recognise(["F1"], {"other": "d__Bacteria;p__P", "F1": "k__Fungi;p__Ascomycota"}).gene, "ITS")

    def test_sintax_s_own_form(self):
        header = "X80725;tax=d:Bacteria,p:Pseudomonadota,g:Escherichia/Shigella;size=3;"
        form = reference.recognise([header])
        self.assertEqual(form.read(header), ("X80725", "d:Bacteria,p:Pseudomonadota,g:Escherichia/Shigella"))
        self.assertEqual(form.read("X1;tax=d:Bacteria, p:Bacillota,c:,g:Bacillus,;")[1], "d:Bacteria,p:Bacillota,g:Bacillus")
        for wrong in ("X;tax=:Bacteria,p:P,g:G;", "X;tax=d:Bacteria,p:P,fg:Oops;", "X;tax=d:Bacteria,p:P,g;", "X;tax=d:Bacteria,g:One;tax=d:Bacteria,g:Other;"):
            with self.subTest(header=wrong), self.assertRaisesRegex(GenusError, "not written as .SINTAX"):
                form.read(wrong)
        marked = reference.recognise([GTDB])      # names of one form inside the accession of another
        with self.assertRaisesRegex(GenusError, "not written as"):
            marked.read("X;tax=d:Bacteria,g:One; d__Bacteria;g__Other")

    def test_pr2_has_nine_ranks_of_its_own(self):
        form = reference.recognise(PR2)
        self.assertEqual((str(form.name), form.gene, "".join(form.ranks), form.ranks["c"]), ("PR2, since release 5", "18S", "dkpcofgst", "subdivision"))
        self.assertEqual([form.read(header) for header in PR2], [
            ("AB353770.1.1740_U", "d:Eukaryota,k:TSAR,p:Alveolata,c:Dinoflagellata,o:Dinophyceae,f:Peridiniales,g:Kryptoperidiniaceae,s:Unruhdinium,t:Unruhdinium_kevei"),
            ("KX000001.1.1400_U", "d:Eukaryota:plas,k:Archaeplastida:plas,p:Chlorophyta:plas,o:Chlorophyceae:plas"),
            ("CP000001.1.1500_U", "d:Bacteria,k:PANNAM,p:Pseudomonadota,o:Gammaproteobacteria,f:Enterobacterales,g:Enterobacteriaceae,s:Escherichia,t:Escherichia_coli")])
        self.assertEqual(set(form.fillers), {"Chlorophyta_X:plas", "Chlorophyceae_X:plas", "Chlorophyceae_XX:plas", "Chlorophyceae_XXX:plas",
                                             "Chlorophyceae_XXX_sp.:plas", "Pseudomonadota_X"})
        for wrong in ("X1.1.9_U|18S_rRNA|nucleus|c|Eukaryota|TSAR|Alveolata|Dinoflagellata|Dinophyceae|Peridiniales|Kryptoperidiniaceae|Unruhdinium",
                      "X1.1.9_U Eukaryota|TSAR|Alveolata|Dinoflagellata|Dinophyceae|Peridiniales|Kryptoperidiniaceae|Unruhdinium|Unruhdinium_kevei"):
            with self.subTest(header=wrong), self.assertRaisesRegex(GenusError, "not written as .PR2, since release 5"):
                form.read(wrong)
        before_5 = PR2[0].replace("|TSAR", "")      # eight ranks
        with self.assertRaisesRegex(GenusError, "does not know how this database writes"):
            reference.recognise([before_5])

    def test_names_that_only_look_like_the_fillers_of_pr2_stay(self):
        form, header = reference.recognise(PR2), "Q{}|18S_rRNA|nucleus|c|Eukaryota|TSAR|Alveolata|{}|{}|Peridiniales|Kryptoperidiniaceae|{}|{}"
        for number, names in enumerate((("MAST-3", "Clade_X_1", "Novel-clade-2", "Xylochytrium_x"), ("Xenophyophorea", "XX", "Dino-Group-I-Clade-1", "Syndinium_sp_A"))):
            self.assertEqual([one.partition(":")[2] for one in form.read(header.format(number, *names))[1].split(",") if one[0] in "cost"], list(names))
        self.assertNotIn("t:", form.read(header.format("n", "A", "B", "Tripos", "Tripos_sp."))[1])
        self.assertEqual(form.read("Q|18S_rRNA|plastid|c|Eukaryota:plas|uncultured:plas|unidentified alga:plas|A:plas|B_X:plas|C:plas|D_XX:plas|E:plas|E_sp.:plas")[1],
                         "d:Eukaryota:plas,c:A:plas,f:C:plas,s:E:plas")      # the mark of an organelle behind any spelling of no name
        for name, kept in (("Unclassified-Harrimaniidae", False), ("Unknown_Order", False), ("Rhizobiales_Incertae_Sedis", False), ("Unclassified-Silinae:plas", False),
                           ("Hypocreomycetidaeincertaesedis", False), ("Uncinocarpus", True), ("Unknownia", True), ("Undella", True), ("Chlamydomonas_incerta", True)):
            with self.subTest(name=name):       # as they stand in PR2 5.1.1
                self.assertEqual("s:" in form.read(header.format("u", "A", "B", name, "x"))[1], kept)

    def test_pr2_s_file_for_utax_is_named_and_the_right_one_is_asked_for(self):
        header = "AB353770.1.1740_U;tax=k:Eukaryota,d:TSAR,p:Alveolata-Dinoflagellata,c:Dinophyceae,o:Peridiniales,f:Kryptoperidiniaceae,g:Unruhdinium,s:Unruhdinium_kevei"
        for one in (header, header.replace("k:Eukaryota,", "k:Eukaryota:plas,")):
            with self.assertRaisesRegex(GenusError, "PR2's file for UTAX.*taxo_long"):
                reference.recognise([one, header])
        self.assertEqual(reference.recognise(["A1;tax=d:Eukaryota,k:TSAR,p:P"]).gene, "18S")

    def test_the_names_that_are_none_are_told_in_few_words(self):
        few, many = Counter({"b_X": 1, "a_X": 5}), Counter({f"Clade{number}_X": number for number in range(1, 40)})
        self.assertEqual(reference.no_names(few), ["«a_X» stands where there is no name; it is left out.", "«b_X» stands where there is no name; it is left out."])
        (said,) = reference.no_names(many)
        self.assertTrue(said.startswith("39 names stand where there is no name; they are left out. Some of them: Clade39_X, Clade38_X,"), said)
        self.assertEqual(said.count("_X"), reference.LISTED)
        self.assertEqual(reference.no_names(Counter()), [])

    def test_unite_s_kingdom_is_no_domain(self):
        """Its file for SINTAX calls the kingdom a domain, and a sequence of no known kingdom keeps its first name."""
        form = reference.recognise(UNITE_ALL)
        self.assertEqual((str(form.name), form.gene), ("SINTAX", "ITS"))
        self.assertEqual([form.read(header) for header in UNITE_ALL], [
            ("Alternaria_alternata|KP124298|SH1205923.10FU", "k:Fungi,p:Ascomycota,c:Dothideomycetes,o:Pleosporales,f:Pleosporaceae,g:Alternaria,s:Alternaria_alternata"),
            ("Fungi_sp|UDB0001|SH1000001.10FU", "k:Fungi"),
            ("Quercus_robur|AB12|SH2", "k:Viridiplantae,p:Anthophyta,c:Eudicotyledonae,o:Fagales,f:Fagaceae,g:Quercus,s:Quercus_robur"),
            ("Eukaryota_sp|AB13|SH3", "k:Eukaryota_kgd_Incertae_sedis")])
        head = "X|A1|SH1;tax=k:Fungi,p:Ascomycota,g:Phialophora,s:"
        for species, kept in (("Phialophora_sp_437", False), ("Phialophora_sp._AB12", False), ("Phialophora_sp_SH1021.10FU", False),
                              ("Phialophora_spinosa", True), ("Phialophora_sporulosa", True), ("Phialophora_x_f._sp._radicicola", True), ("Phialophora_x_f_sp_y", True)):
            with self.subTest(species=species):     # «some species of the genus», with a number or without one, is no species
                self.assertEqual(form.read(head + species)[1].endswith(f",s:{species}"), kept)
        self.assertEqual(reference.recognise([UNITE_ALL[0].replace("d:Fungi", "k:Fungi")]).read(UNITE_ALL[0].replace("d:Fungi", "k:Fungi"))[1].split(",")[0], "k:Fungi")

    def test_unite_s_other_files(self):
        form = reference.recognise(UNITE_GENERAL)
        self.assertEqual((form.gene, form.read(UNITE_GENERAL[0])), ("ITS", (
            "Claroideoglomus_sp|AM076567|SH1229972.10FU|reps", "k:Fungi,p:Glomeromycota,c:Glomeromycetes,o:Entrophosporales,f:Entrophosporaceae,g:Claroideoglomus")))
        table = {"SH1206915.10FU_KC584_refs": "k__Fungi;p__Ascomycota;c__Dothideomycetes;o__Pleosporales;f__Pleosporaceae;g__Alternaria;s__Alternaria_planifunda;sh__SH1206915.10FU"}
        form = reference.recognise(list(table), table)
        self.assertEqual((form.gene, form.read("SH1206915.10FU_KC584_refs")[1]), (
            "ITS", "k:Fungi,p:Ascomycota,c:Dothideomycetes,o:Pleosporales,f:Pleosporaceae,g:Alternaria,s:Alternaria_planifunda"))

    def test_the_gene_is_known_by_the_names_or_said(self):
        plants = ["A1;tax=k:Viridiplantae,p:Streptophyta,g:Quercus", "A2;tax=k:Metazoa,p:Arthropoda,g:Apis"]
        with self.assertRaisesRegex(GenusError, "cannot tell which gene this database is of. Say it: 16S, 18S, ITS"):
            reference.recognise(plants)
        self.assertEqual(reference.recognise(plants, gene="ITS").gene, "ITS")
        self.assertEqual(reference.recognise(plants, gene="ITS").read(plants[0])[1], "k:Viridiplantae,p:Streptophyta,g:Quercus")
        both = ["A1;tax=d:Eukaryota,k:Fungi,p:Ascomycota", "A2;tax=d:Eukaryota,p:P", "A3;tax=d:Fungi,p:P"]      # a name has one rank in all of them
        form = reference.recognise(both, gene="ITS")
        self.assertEqual([form.read(header)[1] for header in both], ["d:Eukaryota,k:Fungi,p:Ascomycota", "d:Eukaryota,p:P", "k:Fungi,p:P"])
        form = reference.recognise(["A1;tax=d:Bacteria,g:Bacillus", "A2;tax=k:Eukaryota,p:P"], gene="18S")      # with bacteria beside, as PR2 has them
        self.assertEqual((form.gene, form.read("A2;tax=k:Eukaryota,p:P")[1]), ("18S", "d:Eukaryota,p:P"))
        with self.assertRaisesRegex(GenusError, "not written as"):      # a kingdom is no domain
            form.read("A3;tax=k:Fungi,p:Ascomycota")
        self.assertEqual(reference.recognise(["A1 d__Eukaryota;p__Chlorophyta"]).gene, "18S")
        self.assertEqual(reference.recognise(["A1 Fungi;Ascomycota;Alternaria"], fields="kpg").gene, "ITS")
        for headers, gene in (([GTDB], "ITS"), (["X;tax=d:Bacteria,g:Bacillus"], "18S"), (["X;tax=k:Fungi,g:Alternaria"], "16S"),
                              (["X;tax=k:Fungi,g:Alternaria"], "18S"), (plants, "18S")):
            with self.subTest(gene=gene), self.assertRaisesRegex(GenusError, f"This is no database of the {gene}"):
                reference.recognise(headers, gene=gene)

    def test_an_unknown_form_is_refused_with_its_header_and_read_when_its_fields_are_named(self):
        header = "S000001 Bacteria;x17;Bacillota;Bacilli;Lactobacillus"
        with self.assertRaisesRegex(GenusError, "S000001 Bacteria;x17"):
            reference.recognise([header])
        for good, bad in ((GTDB, "Q1 Bacteria;p__One"), ("X;tax=d:Bacteria,g:Bacillus;", "X2 d:Bacteria"), (PR2[0], PR2[0].replace("|TSAR", "")),
                          (SILVA_144[0], "AB1.1.1400 Fungi;x")):
            with self.subTest(header=bad), self.assertRaisesRegex(GenusError, "not written in one way: .*, but " + re.escape(bad)):
                reference.recognise([good, good, bad, good])     # the one that does not fit is the one that is shown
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

    def its(self, gene="d:Fungi"):
        """A small file of UNITE's, with what VSEARCH is asked of it."""
        source = self.folder / "utax_reference_dataset_all_20.11.2026.fasta"
        source.write_text("".join(f">{header.replace('d:Fungi', gene)}\nACGTACGTACGT\n" for header in UNITE_ALL), encoding="ascii")

        def tried(folder, argv):
            self.assertEqual(argv[argv.index("--db") + 1], "whole.fa.gz")
            asked = (folder / argv[argv.index("--sintax") + 1]).read_text(encoding="ascii")
            (folder / argv[argv.index("--tabbedout") + 1]).write_text("".join(f"{line[1:]}\t\t+\t{line.partition(';tax=')[2].rstrip(';')}\n" for line in asked.splitlines()
                                                                              if line[0] == ">"), encoding="ascii")
        self.programs.answers["try_the_reference"] = tried
        return source

    def test_a_reference_of_the_its_is_compared_whole_and_never_cut(self):
        target = reference.prepare(self.programs, self.its(), self.references, "unite", self.ABOUT, [primers.PAIRS["ITS3-ITS4"]])
        manifest = reference.load(target)
        self.assertEqual((manifest["schema_version"], manifest["gene"], manifest["ranks"], sorted(manifest["files"])), (
            2, "ITS", {"k": "kingdom", "p": "phylum", "c": "class", "o": "order", "f": "family", "g": "genus", "s": "species"}, ["whole"]))
        self.assertEqual((manifest["files"]["whole"]["domains"], manifest["files"]["whole"]["nameless_left_out"]), ({"Fungi": 1, "Viridiplantae": 1}, 2))
        self.assertEqual((manifest["files"]["whole"]["tried"]["own_genus"], [one[0] for one in self.programs.asked]), (2, ["try the reference"]))
        self.assertEqual([reference.used(manifest, primers.PAIRS[key]) for key in ("ITS3-ITS4", "ITS1F-ITS2")], ["whole", "whole"])
        self.assertIsNone(reference.only_fungi(manifest))
        with self.assertRaisesRegex(GenusError, "its sequences are compared whole"):
            reference.add_cut(self.programs, target, primers.PAIRS["ITS3-ITS4"])
        for pair, words in (("V4", "copy the 16S, and the reference is of the ITS"), ("18S-V4", "copy the 18S, and the reference is of the ITS")):
            with self.subTest(pair=pair), self.assertRaisesRegex(GenusError, words):
                reference.add_cut(self.programs, target, primers.PAIRS[pair])
            with self.assertRaisesRegex(GenusError, words):
                reference.prepare(self.programs, self.its(), self.references, "other", self.ABOUT, [primers.PAIRS[pair]])

    def test_a_sequence_of_the_its_that_names_nothing_is_left_out(self):
        """It takes votes from the names of its neighbours; what is said to be a plant and nothing more still tells plants from fungi."""
        for tax, out in (("k:Fungi", True), ("k:Eukaryota_kgd_Incertae_sedis", True), ("k:unidentified", True), ("d:Eukaryota", True), ("k:Viridiplantae", False),
                         ("k:Metazoa", False), ("k:Fungi,p:Ascomycota", False), ("d:Eukaryota,k:Fungi", False), ("k:Fungi,s:Fungus_x", False)):
            with self.subTest(tax=tax):
                self.assertEqual(reference.nameless(tax), out)
        source = self.its()
        source.write_text("".join(f">A{number};tax={tax}\nACGTACGTACGT\n" for number, tax in enumerate((
            "d:Fungi", "d:Fungi,p:Ascomycota", "d:Fungi,p:Fungi_phy_Incertae_sedis", "d:Metazoa", "d:Eukaryota", "d:Eukaryota_kgd_Incertae_sedis,p:unidentified"))), encoding="ascii")
        folder = reference.prepare(self.programs, source, self.references, "few", self.ABOUT, [])
        manifest = reference.load(folder)
        with gzip.open(folder / "whole.fa.gz", "rt") as stream:
            self.assertEqual([line.strip() for line in stream if line[0] == ">"], [">A1;tax=k:Fungi,p:Ascomycota;", ">A3;tax=k:Metazoa;"])
        self.assertEqual((manifest["files"]["whole"]["sequences"], manifest["files"]["whole"]["nameless_left_out"]), (2, 4))
        self.assertIn("4 sequences are called a fungus and nothing more, or not even that. They are left out", " ".join(manifest["form"]["notes"]))
        source.write_text(">A1;tax=d:Fungi\nACGTACGTACGT\n>A2;tax=d:Fungi,p:unidentified\nACGTACGTACGT\n", encoding="ascii")
        with self.assertRaisesRegex(GenusError, "No sequence of the database is named further than a kingdom"):
            reference.prepare(self.programs, source, self.references, "none", self.ABOUT, [])
        self.assertEqual([path.name for path in self.references.iterdir() if path.is_dir()], ["few"])

    def test_a_reference_of_fungi_alone_is_told_to_be_so(self):
        source = self.its()
        source.write_text("".join(f">{header}\nACGTACGTACGT\n" for header in UNITE_ALL[:2]), encoding="ascii")
        manifest = reference.load(reference.prepare(self.programs, source, self.references, "fungi", self.ABOUT, []))
        self.assertIn("The reference fungi has only fungi: a plant or an animal", str(reference.only_fungi(manifest)))
        self.assertIsNone(reference.only_fungi({**manifest, "gene": "18S"}))

    def test_a_reference_of_the_18s_is_cut_and_keeps_its_ranks(self):
        source = self.folder / "pr2_version_5.1.1_SSU_taxo_long.fasta"
        source.write_text("".join(f">{header}\nACGTACGTACGT\n" for header in PR2), encoding="ascii")
        row = "AB353770.1.1740_U;tax=d:Eukaryota,k:TSAR,g:Kryptoperidiniaceae,s:Unruhdinium,t:Unruhdinium_kevei;"
        self.programs.answers["cut_the_reference"] = lambda folder, argv: (folder / argv[argv.index("-o") + 1]).write_text(f">{row}\nGTAC\n", encoding="ascii")
        for answer, own in (("s:Unruhdinium", 1), ("g:Kryptoperidiniaceae", 0)):     # the genus is under the letter s
            self.programs.answers["try_the_reference"] = lambda folder, argv, answer=answer: (folder / argv[argv.index("--tabbedout") + 1]).write_text(
                f"{row}\t\t+\td:Eukaryota,{answer}\n", encoding="ascii")
            manifest = reference.load(reference.prepare(self.programs, source, self.references, f"pr2-{own}", self.ABOUT, [primers.PAIRS["18S-V4"]]))
            self.assertEqual((manifest["gene"], sorted(manifest["files"]), manifest["files"]["18S-V4"]["tried"]["own_genus"]), ("18S", ["18S-V4", "whole"], own))
        self.assertEqual(manifest["ranks"], {**reference.PR2_RANKS})
        self.assertEqual((manifest["files"]["whole"]["named"]["subdivision"], manifest["files"]["whole"]["named"]["genus"]), (1, 2))
        self.assertEqual((reference.used(manifest, primers.PAIRS["18S-V4"]), reference.used(manifest, primers.PAIRS["18S-V9"])), ("18S-V4", "whole"))

    def test_genes_that_end_before_a_primer_at_the_very_end_are_in_its_cut(self):
        """Whoever read them with that primer cut it off: they have the whole region, and are not lost."""
        source = self.folder / "pr2_version_5.1.1_SSU_taxo_long.fasta"
        source.write_text("".join(f">{header}\nACGTACGTACGT\n" for header in PR2), encoding="ascii")
        v9, own = primers.PAIRS["18S-V9"], "ACCTGA" * 15
        row = "{};tax=d:Eukaryota,k:TSAR,g:Kryptoperidiniaceae;"
        begun = {"both-primers": own + v9.tail + "GTAGGTG", "ends-there": own + v9.tail, "a-little-more": own + v9.tail + "GTAGG", "one-other-letter": own + v9.tail.replace("CGTAA", "CGTGA"),
                 "in-its-last-letters": own + v9.tail[:14], "two-other-letters": own + v9.tail.replace("CGTAA", "CATGA"), "before-it": own + "GTCGTA", "too-long": own * 3 + v9.tail,
                 "too-short": "ACCTGA" * 3 + v9.tail, "nearly-twice": own + v9.tail[:11] + v9.tail + "GT"}      # the last place is the end
        self.programs.answers["cut_the_reference"] = lambda folder, argv: (folder / argv[argv.index("-o") + 1]).write_text(
            f">{row.format('both-primers')}\n{own + v9.tail}\n", encoding="ascii")
        self.programs.answers["cut_the_sequences_that_end_before_the_primer"] = lambda folder, argv: (folder / argv[argv.index("-o") + 1]).write_text(
            "".join(f">{row.format(name)}\n{letters}\n" for name, letters in begun.items()), encoding="ascii")
        self.programs.answers["try_the_reference"] = lambda folder, argv: (folder / argv[argv.index("--tabbedout") + 1]).write_text(
            f"{row.format('both-primers')}\t\t+\td:Eukaryota\n", encoding="ascii")
        target = reference.prepare(self.programs, source, self.references, "pr2", self.ABOUT, [v9])
        with gzip.open(target / "18S-V9.fa.gz", "rt") as stream:
            lines = stream.read().splitlines()
        cut = {header[1:].split(";")[0]: letters for header, letters in zip(lines[::2], lines[1::2])}
        self.assertEqual(cut, {"both-primers": own + v9.tail, "ends-there": own + v9.tail, "a-little-more": own + v9.tail,
                               "one-other-letter": begun["one-other-letter"], "in-its-last-letters": begun["in-its-last-letters"],
                               "nearly-twice": begun["nearly-twice"][:-2]})
        entry = reference.load(target)["files"]["18S-V9"]
        self.assertEqual((entry["sequences"], entry["ended_before_the_primer"]["sequences"], entry["ended_before_the_primer"]["tail"]), (6, 5, v9.tail))
        self.assertEqual(sorted(path.name for path in target.iterdir()), ["18S-V9.fa.gz", "reference.json", "whole.fa.gz"])

    def test_a_reference_made_before_there_were_other_genes(self):
        target = reference.prepare(self.programs, self.source, self.references, "old", self.ABOUT, [])
        manifest = json.loads((target / "reference.json").read_text(encoding="utf-8"))
        ranks = manifest.pop("ranks")
        self.assertEqual((manifest.pop("gene"), manifest.pop("schema_version")), ("16S", 2))
        (target / "reference.json").write_text(json.dumps({**manifest, "schema_version": 1}), encoding="utf-8")
        found = reference.load(target)
        self.assertEqual((found["gene"], list(found["ranks"].items()), found["schema_version"]), ("16S", list(ranks.items()), 2))
        self.assertEqual([one["id"] for one in reference.listed(self.references)], ["old"])
        reference.add_cut(self.programs, target, primers.PAIRS["V4"])
        self.assertEqual(json.loads((target / "reference.json").read_text(encoding="utf-8"))["schema_version"], 2)
        self.assertEqual(list(reference.load(target)["ranks"].items()), list(ranks.items()))

    def test_the_ranks_stand_from_the_highest_down_however_the_record_was_written(self):
        """A cut writes reference.json anew with its keys by the alphabet: the tables of the phyla then had the names of the genera."""
        target = reference.prepare(self.programs, self.source, self.references, "one", self.ABOUT, [])
        manifest = json.loads((target / "reference.json").read_text(encoding="utf-8"))
        for ranks in (reference.RANKS, reference.PR2_RANKS):
            for order in (sorted(ranks), sorted(ranks, reverse=True)):
                (target / "reference.json").write_text(json.dumps({**manifest, "ranks": {letter: ranks[letter] for letter in order}}), encoding="utf-8")
                self.assertEqual(list(reference.load(target)["ranks"].items()), list(ranks.items()))
        self.assertEqual(list(reference.PR2_RANKS), [*"dkpcofgst"])
        self.assertEqual([letter for letter in reference.PR2_RANKS if letter in reference.RANKS], list(reference.RANKS))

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
        (self.references / "later" / "reference.json").write_text(json.dumps({**manifest, "schema_version": 3}), encoding="utf-8")
        (self.references / ".x.preparing-1").mkdir()
        self.assertEqual([one["id"] for one in reference.listed(self.references)], ["silva-144"])
        self.assertEqual(reference.listed(self.folder / "nothing"), [])

    def test_what_a_file_says_about_itself(self):
        found = reference.suggest(self.source)
        self.assertEqual((found["id"], found["name"], found["version"], found["licence"]), ("silva-144", "SILVA SSU Ref NR 99", "144", "CC BY 4.0"))
        self.assertEqual((found["form"], found["problem"], len(found["headers"])), ("SILVA, since release 144", "", 3))
        self.assertEqual(found["gene"], "16S")
        found = reference.suggest(self.its())
        self.assertEqual((found["id"], found["gene"], found["version"], found["licence"], found["problem"]), ("unite-all-2026-11-20", "ITS", "2026-11-20", "CC BY 4.0", ""))
        self.assertTrue(found["citation"].endswith("The release for all eukaryotes of 2026-11-20, doi:10.15156/BIO/3671846"), found["citation"])
        later = self.its().rename(self.folder / "utax_reference_dataset_19.02.2027.fasta")
        found = reference.suggest(later)
        self.assertEqual((found["id"], found["name"], found["citation"].rsplit(". ", 1)[1]), ("unite-fungi-2027-02-19", "UNITE, fungi", "The release for fungi of 2027-02-19"))
        pr2 = self.folder / "pr2_version_5.1.1_SSU_taxo_long.fasta.gz"
        pr2.write_bytes(gzip.compress("".join(f">{header}\nACGT\n" for header in PR2).encode("ascii")))
        found = reference.suggest(pr2)
        self.assertEqual((found["id"], found["gene"], found["name"], found["version"], found["form"]), ("pr2-5.1.1", "18S", "PR2 SSU", "5.1.1", "PR2, since release 5"))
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

    def test_a_name_is_counted_with_all_that_stands_above_it(self):
        counts = reference.Counts()
        for family in "AB":     # a phylum whose name holds what a genus looks like
            counts.add(f"d:Bacteria,p:tag:G,f:{family},g:G", 100)
        self.assertEqual(counts.summary()["different_names"], {"domain": 1, "phylum": 1, "family": 2, "genus": 2})


if __name__ == "__main__":
    unittest.main()
