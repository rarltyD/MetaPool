"""Reading a Kaiju index archive only as far as its .fmi header (tests/runtime/check_kaiju_index_headers.py).

The released .tgz holds names.dmp, nodes.dmp and then the .fmi (kaiju_db_nr_euk_2023-05-10.tgz, read on
27.11.2026); a .fmi of more than 8 GiB has its tar size in GNU base-256 or in a pax record."""
from pathlib import Path
import random
import struct
import sys
import tarfile
import unittest
import zlib

ROOT = Path(__file__).resolve().parents[2]
if not (ROOT / "tests" / "runtime" / "check_kaiju_index_headers.py").exists():
    raise unittest.SkipTest("tests/runtime/check_kaiju_index_headers.py is not in this copy")
sys.path.insert(0, str(ROOT / "tests" / "runtime"))
from check_kaiju_index_headers import read_head, tar_number  # noqa: E402

ALPHABET = b"*ACDEFGHIKLMNPQRSTVWY"
NR_EUK_2023 = {"bwt_length": 130324395030, "sequences": 321502795, "fmi_bytes": 186913335961}


def fmi_start(length: int, sequences: int, sa_length: int | None = None) -> bytes:
    """The first bytes of a .fmi as kaiju-mkfmi writes them (the layout mpfmi.cpp reads), then names."""
    head = struct.pack("<qii", length, sequences, len(ALPHABET)) + ALPHABET
    head += struct.pack("<qqiiii", length if sa_length is None else sa_length, 4062590382, 5, 6, 0, 0)
    head += bytes(16) + struct.pack("<i", sequences)
    return head + bytes(400)


def member(name: str, data: bytes, size: int | None = None, tar_format: int = tarfile.GNU_FORMAT) -> bytes:
    info = tarfile.TarInfo(name)
    info.size = len(data) if size is None else size
    info.mtime = 1684056494  # 2023-05-14 09:28:14 UTC, the .fmi of nr_euk 2023
    return info.tobuf(format=tar_format) + data + bytes(-len(data) % 512)


def archive(fmi: bytes, tar_format: int = tarfile.GNU_FORMAT, fmi_size: int | None = None) -> bytes:
    rng = random.Random(7)
    names = bytes(rng.choice(b"0123456789\t|abcdefghij\n") for _ in range(70000))
    nodes = bytes(rng.choice(b"0123456789\t|\n") for _ in range(30000))
    return (member("names.dmp", names, tar_format=tar_format) + member("nodes.dmp", nodes, tar_format=tar_format)
            + member("kaiju_db_nr_euk.fmi", fmi, fmi_size, tar_format) + bytes(rng.getrandbits(8) for _ in range(200000)))


def gzip_chunks(raw: bytes, size: int = 4096) -> list[bytes]:
    packer = zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    data = packer.compress(raw) + packer.flush()
    return [data[at:at + size] for at in range(0, len(data), size)]


class ReadHeadTests(unittest.TestCase):
    def check_nr_euk_2023(self, tar_format: int) -> None:
        chunks = gzip_chunks(archive(fmi_start(NR_EUK_2023["bwt_length"], NR_EUK_2023["sequences"]), tar_format,
                                     NR_EUK_2023["fmi_bytes"]))
        result = read_head(iter(chunks))
        self.assertEqual(result["stopped"], "read the .fmi header")
        self.assertEqual([(m["name"], m["bytes"]) for m in result["members"]],
                         [("names.dmp", 70000), ("nodes.dmp", 30000), ("kaiju_db_nr_euk.fmi", NR_EUK_2023["fmi_bytes"])])
        self.assertEqual(result["members"][2]["mtime_utc"], "2023-05-14 09:28:14")
        fmi = result["fmi"]
        self.assertEqual((fmi["bwt_length"], fmi["sequences"], fmi["letters"]),
                         (130324395030, 321502795, 130002892235))
        self.assertEqual(fmi["alphabet"], ALPHABET.decode())
        self.assertTrue(fmi["suffix_array_agrees"])
        self.assertEqual(fmi["mod_65536"], 29718)
        self.assertFalse(fmi["error_by_the_rule"])
        # it stops at the header: the rest of the archive is not taken
        self.assertLess(result["compressed_bytes_read"], sum(map(len, chunks)))

    def test_a_gnu_base256_size(self):
        self.check_nr_euk_2023(tarfile.GNU_FORMAT)

    def test_a_pax_size(self):
        self.check_nr_euk_2023(tarfile.PAX_FORMAT)

    def test_an_affected_length(self):
        result = read_head(iter(gzip_chunks(archive(fmi_start(118882295, 300000)))))
        self.assertEqual((result["fmi"]["mod_65536"], result["fmi"]["error_by_the_rule"]), (65527, True))

    def test_a_suffix_array_header_that_disagrees_is_said(self):
        result = read_head(iter(gzip_chunks(archive(fmi_start(118882295, 300000, sa_length=118882294)))))
        self.assertFalse(result["fmi"]["suffix_array_agrees"])

    def test_a_short_input_says_where_it_ended(self):
        chunks = gzip_chunks(archive(fmi_start(118882295, 300000)))
        result = read_head(iter(chunks[:3]))
        self.assertNotIn("fmi", result)
        self.assertEqual(result["stopped"], "the input ended before the .fmi")

    def test_a_gzip_of_several_members(self):
        raw = archive(fmi_start(118882295, 300000))
        chunks = gzip_chunks(raw[:50000]) + gzip_chunks(raw[50000:])
        self.assertEqual(read_head(iter(chunks))["fmi"]["bwt_length"], 118882295)

    def test_tar_numbers(self):
        self.assertEqual(tar_number(b"00000001750\0"), 1000)
        self.assertEqual(tar_number(bytes([0x80]) + NR_EUK_2023["fmi_bytes"].to_bytes(11, "big")),
                         NR_EUK_2023["fmi_bytes"])


if __name__ == "__main__":
    unittest.main()
