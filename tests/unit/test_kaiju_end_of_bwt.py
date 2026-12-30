"""The Kaiju 1.10.3 error at the end of the BWT (docs/kaiju_last_letter_bug.md): the rule.

The lengths are those of tests/runtime/check_kaiju_end_of_bwt.py and check_kaiju_fmi_probe.sh, where the
pinned Kaiju builds and Kaiju's own compactfmi.c showed the error exactly at these lengths."""
import unittest

from metapool.database.format import kaiju_end_of_bwt_error


class KaijuEndOfBwtTests(unittest.TestCase):
    def test_the_lengths_the_checks_found_wrong(self):
        for length in (131000, 196480, 196607, 196608, 3014528, 3014620, 3014656, 5046271, 118882295):
            with self.subTest(length=length):
                self.assertTrue(kaiju_end_of_bwt_error(length))

    def test_the_lengths_the_checks_found_right(self):
        # 65408..65536 lie in the first 2^16 block, where the missing counts are zero; 121582305 is the
        # SLEN the first report gave, not the BWT length (118582295 letters + 300000 proteins = 118882295);
        # 174117896 is viruses_refseq_237; the last six are the parts of nr_euk 2026
        for length in (65000, 65407, 65408, 65450, 65535, 65536, 65537, 275169, 3014527, 3014657, 121582305,
                       174117896, 65012749992, 65012763119, 65012745808, 65012759262, 65012771225, 65012760062):
            with self.subTest(length=length):
                self.assertFalse(kaiju_end_of_bwt_error(length))

    def test_the_index2_rows_of_l_512(self):
        # N1 << 8 == L only at 512 (N1 = 2 up to L = 131072), where Kaiju takes off an index2 row
        self.assertTrue(kaiju_end_of_bwt_error(512))
        for length in (1, 256, 511, 513, 768, 1024, 65536 * 2 + 512):
            with self.subTest(length=length):
                self.assertFalse(kaiju_end_of_bwt_error(length))
        ex1, ex2 = 16, 8
        for length in range(2, 1 << 20):
            n1 = ((length - 1) >> ex1) + 2
            if n1 << ex1 == length:
                n1 -= 1
            if n1 << ex2 == length:
                self.assertEqual(length, 512)

    def test_about_one_length_in_508(self):
        affected = sum(kaiju_end_of_bwt_error(length) for length in range(65536 * 10, 65536 * 20))
        self.assertEqual(affected, 129 * 10)


if __name__ == "__main__":
    unittest.main()
