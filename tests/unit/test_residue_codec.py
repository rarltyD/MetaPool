import io
import random
import unittest

from metapool.results import residue_codec as codec

# every group value 0..7999 as its three letters, in value order
TRIPLES = [bytes((codec.ALPHABET[v // 400], codec.ALPHABET[v // 20 % 20], codec.ALPHABET[v % 20]))
           for v in range(8000)]


def reference_encode(letters: bytes) -> bytes:
    """Bit by bit, straight from the format description."""
    codes = [codec.ALPHABET.index(c) for c in letters]
    codes += [0] * (-len(codes) % 3)
    bits = 0
    for g in range(len(codes) // 3):
        bits |= (codes[3 * g] * 400 + codes[3 * g + 1] * 20 + codes[3 * g + 2]) << (13 * g)
    size = (13 * (len(codes) // 3) + 7) // 8
    return bits.to_bytes(size, "little") + bytes(codec.PADDING)


class ResidueCodecTest(unittest.TestCase):
    def setUp(self):
        self.random = random.Random(19)

    def letters(self, count: int) -> bytes:
        return bytes(self.random.choice(codec.ALPHABET) for _ in range(count))

    def test_bytes_equal_the_format_description(self):
        for count in [0, 1, 2, 3, 4, 23, 24, 25, 47, 48, 49, 100, 1001]:
            letters = self.letters(count)
            packed = codec.encode(letters)
            self.assertEqual(packed, reference_encode(letters), count)
            self.assertEqual(len(packed), codec.encoded_size(count))

    def test_stream_of_any_blocks_equals_one_pass(self):
        letters = self.letters(5000)
        sink = io.BytesIO()
        encoder = codec.Encoder(sink)
        position = 0
        while position < len(letters):
            step = self.random.choice([1, 2, 5, 23, 24, 25, 97, 700])
            encoder.write(letters[position:position + step])
            position += step
        self.assertEqual(encoder.close(), len(letters))
        self.assertEqual(sink.getvalue(), codec.encode(letters))

    def test_round_trip_and_random_ranges(self):
        letters = self.letters(3001)
        packed = codec.encode(letters)
        cut = len(packed) - codec.PADDING
        whole = cut - cut % 13
        self.assertEqual(codec.decode_chunks(packed[:whole]), letters[:whole // 13 * 24])
        for _ in range(500):
            start = self.random.randrange(len(letters) + 1)
            end = self.random.randrange(start, len(letters) + 1)
            self.assertEqual(codec.read_letters(packed, start, end), letters[start:end])
        self.assertEqual(codec.read_letters(packed, 0, len(letters)), letters)

    def test_codes_keep_the_byte_order(self):
        self.assertEqual(sorted(codec.ALPHABET), list(codec.ALPHABET))
        self.assertEqual(len(set(TRIPLES)), 8000)
        self.assertEqual(sorted(TRIPLES), TRIPLES)

    def test_every_group_value_decodes_and_encodes_back(self):
        # all 8000 triples in one stream (decode's lane division is exact for each)
        letters = b"".join(TRIPLES)
        packed = codec.encode(letters)
        self.assertEqual(packed, reference_encode(letters))
        self.assertEqual(codec.read_letters(packed, 0, len(letters)), letters)
        many = letters * 30  # more than one 8192-chunk piece
        self.assertEqual(codec.read_letters(codec.encode(many), 0, len(many)), many)

    def test_lane_division_is_exact_for_every_13_bit_value(self):
        # all 8192 values, 8000..8191 included (damage: first code 20 -> '?')
        bits = 0
        for v in range(8192):
            bits |= v << (13 * v)
        data = bits.to_bytes(13 * 8192 // 8, "little")
        expected = bytes(c for v in range(8192) for c in (v // 400, v // 20 % 20, v % 20))
        self.assertEqual(codec._decode(data), expected)
        self.assertEqual(codec.decode_chunks(data[:13 * 1000]), b"".join(TRIPLES))
        for v in (8000, 8001, 8100, 8190, 8191):
            with self.assertRaises(ValueError):
                codec.decode_chunks((v << 13).to_bytes(13, "little"))

    def test_a_damaged_offset_never_asks_for_letters_that_are_not_there(self):
        """An offset of 2^44 in the middle of a part: the letters missing from the file were made up as zeros, 9 TB of them."""
        letters = b"ACDEFG"
        for source in (codec.PackedLetters(codec.encode(letters), len(letters)), letters):
            reader = codec.SequentialReader(source)
            self.assertEqual(bytes(reader(0, 6)), letters)
            for start, end in ((0, 1 << 44), (1 << 44, 6), (5, 3), (-1, 2), (0, 7)):
                with self.subTest(start=start, end=end), self.assertRaisesRegex(ValueError, "outside the packed residues"):
                    reader(start, end)

    def test_refuses_other_letters_and_damage(self):
        for bad in [b"B", b"X", b"a", b"*", b"\n"]:
            with self.assertRaises(ValueError):
                codec.encode(b"ACD" + bad)
        with self.assertRaises(ValueError):
            codec.decode_chunks(b"\xff" * 13)
        with self.assertRaises(ValueError):
            codec.encode_chunks(b"A" * 23)


if __name__ == "__main__":
    unittest.main()
