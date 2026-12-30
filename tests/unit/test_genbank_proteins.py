"""Proteins of GenBank files by the rules of kaiju-gbk2faa.pl."""
from pathlib import Path
import tempfile
import unittest

from metapool.database.genbank_proteins import amino_letters, gbk_proteins, merged_taxa

GENBANK = b'''LOCUS       NC_000001               1200 bp    DNA     linear   VRL 01-JAN-2026
FEATURES             Location/Qualifiers
     source          1..1200
                     /organism="Example virus"
                     /db_xref="taxon:111"
     CDS             1..300
                     /product="one line"
                     /protein_id="YP_000001.1"
                     /db_xref="GeneID:1"
                     /translation="MKBZX*acd"
     CDS             301..900
                     /protein_id="YP_000002.1"
                     /translation="MSTNPKPQRKTKRNTNRRPQDVKFPGGGQIVGGVYLLPRRGPRLGVRAT
                     RKTSERSQPRGRRQPIPKARRPEGRTWAQPGYPWPLYGNEGCGWAGWLLSPRGSRPSW
                     GPTDPRRRSRNLGKVIDTLTCGFADLMGYIPLVGAPLGGAARA"
     CDS             901..1000
                     /note="no protein_id of its own"
                     /translation="XX**"
ORIGIN
        1 atgaaa
//
LOCUS       NC_000002                300 bp    DNA     linear   VRL 01-JAN-2026
     source          1..300
                     /db_xref="taxon:222"
     CDS             1..300
                     /protein_id="YP_000003.1"
                     /translation="MA
                     CD"
//
'''


class GenbankProteinTests(unittest.TestCase):
    def test_letters_follow_the_perl_rules(self):
        self.assertEqual(amino_letters(b'MKBZX*J acd-12"'), b"MKDEacd")  # B->D, Z->E; X, *, J and blanks go
        self.assertEqual(amino_letters(b"bz"), b"")  # only capital B and Z are translated

    def test_translations_names_and_taxa(self):
        records = list(gbk_proteins(GENBANK.splitlines(keepends=True)))
        self.assertEqual(records[0], (b"YP_000001.1", b"111", b"MKDEacd"))
        self.assertEqual(records[1][:2], (b"YP_000002.1", b"111"))
        self.assertEqual(records[1][2], b"MSTNPKPQRKTKRNTNRRPQDVKFPGGGQIVGGVYLLPRRGPRLGVRAT"
                                        b"RKTSERSQPRGRRQPIPKARRPEGRTWAQPGYPWPLYGNEGCGWAGWLLSPRGSRPSW"
                                        b"GPTDPRRRSRNLGKVIDTLTCGFADLMGYIPLVGAPLGGAARA")
        # as the Perl script: the last protein_id seen names it; no letters are left
        self.assertEqual(records[2], (b"YP_000002.1", b"111", b""))
        self.assertEqual(records[3], (b"YP_000003.1", b"222", b"MACD"))
        self.assertEqual(len(records), 4)

    def test_a_translation_before_any_name_or_taxon_is_reported_as_none(self):
        text = b'     CDS  1..3\n                     /translation="MA"\n'
        self.assertEqual(list(gbk_proteins(text.splitlines(keepends=True))), [(None, None, b"MA")])

    def test_merged_taxa(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "merged.dmp"
            path.write_bytes(b"12\t|\t74109\t|\n30\t|\t29\t|\n")
            self.assertEqual(merged_taxa(path), {b"12": b"74109", b"30": b"29"})


if __name__ == "__main__":
    unittest.main()
