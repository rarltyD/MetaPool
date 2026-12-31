"""A full disk is an error, never a file taken for whole.

Kaiju's own programs (kaiju-mkbwt, kaiju-mkfmi, kaiju-convertNR) do not look whether a write succeeds and end with 0."""
from pathlib import Path
import struct
import sys
import tempfile
import unittest

import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from metapool.database.format import OWN_LETTERS, check_bwt_and_sa, check_fmi  # noqa: E402
from metapool.engines.kaiju.registry import EngineError  # noqa: E402


def index_files(prefix: Path, records: int, residues: int, names: int, exponent: int = 5, entry: int = 3) -> None:
    """Files of the sizes and headers kaiju-mkbwt and kaiju-mkfmi write (compared with 43 real ones)."""
    length, letters = records + residues, len(OWN_LETTERS)
    samples = ((length - 1) >> exponent) - ((records - 1) >> exponent)
    stored = (length >> exponent) - (records >> exponent)  # Kaiju's own count: one fewer for some databases
    header = struct.pack("<qii", length, records, letters) + OWN_LETTERS
    body = struct.pack("<qqii", length, stored, exponent, entry) + bytes(52 - 24 + records + names + 12 * records)
    rows1, rows2 = ((length - 1) >> 16) + 2, ((length - 1) >> 8) + 2
    fm = struct.pack("<iqii", letters, length, rows1, rows2) + bytes(length + (rows1 * 8 + rows2 * 2) * letters
                                                                     + (letters + 1) * 4)
    Path(f"{prefix}.bwt").write_bytes(header + bytes(length))
    Path(f"{prefix}.sa").write_bytes(body + bytes(samples * entry))
    Path(f"{prefix}.fmi").write_bytes(header + body + bytes(stored * entry) + fm)


class WholeIndexTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.prefix = Path(self.folder.name) / "part0001"

    def test_whole_files_pass(self):
        for shape in ((1, 700, 9), (32, 5001, 300), (64, 5000, 700), (33, 70000, 256), (3, 29, 12)):
            with self.subTest(shape=shape):
                index_files(self.prefix, *shape)
                check_bwt_and_sa(self.prefix, *shape)
                check_fmi(f"{self.prefix}.fmi", *shape)

    def test_a_file_cut_anywhere_is_refused(self):
        shape = (32, 5001, 300)
        for suffix in (".bwt", ".sa", ".fmi"):
            index_files(self.prefix, *shape)
            path = Path(f"{self.prefix}{suffix}")
            whole = path.read_bytes()
            for keep in (0, 10, 40, 60, 500, len(whole) // 2, len(whole) - 1):
                # cut at its end, and with a piece missing inside (a write that failed, then one that did not)
                for data in (whole[:keep], whole[:keep] + whole[min(keep + 64, len(whole)):]):
                    if data == whole:
                        continue
                    path.write_bytes(data)
                    with self.subTest(file=suffix, keep=keep, size=len(data)), self.assertRaises(EngineError):
                        check_bwt_and_sa(self.prefix, *shape)
                        check_fmi(f"{self.prefix}.fmi", *shape)
            path.unlink()
            with self.subTest(file=suffix, missing=True), self.assertRaises((EngineError, OSError)):
                check_bwt_and_sa(self.prefix, *shape)
                check_fmi(f"{self.prefix}.fmi", *shape)

    def test_the_index_of_other_proteins_is_refused(self):
        index_files(self.prefix, 32, 5001, 300)
        for shape in ((31, 5002, 300), (32, 5002, 299), (32, 5001, 299)):
            with self.subTest(shape=shape), self.assertRaises(EngineError):
                check_fmi(f"{self.prefix}.fmi", *shape)


class ShortIndexTests(unittest.TestCase):
    def test_too_few_letters_for_an_index_of_kaiju_are_refused_in_words(self):
        """kaiju-mkfmi divides by a tenth of the length and ended with a division by zero, exit code -8 and no word."""
        from unittest.mock import Mock
        from metapool.engines.kaiju.adapter import KaijuAdapter

        class Started(Exception):
            pass
        engine = Mock(platform="linux")
        adapter = KaijuAdapter(engine, Mock(run=Mock(side_effect=Started)))
        with tempfile.TemporaryDirectory() as folder:
            proteins = Path(folder) / "part0002.faa"
            for text, too_few in ((">a_1\nMKV\n>b_1\nMKV\n", True), (">a_1\nMKVLA\n>b_1\nMK\n", True), (">a_1\nMKVLA\n>b_1\nMKV\n", False),
                                  (">a_1\nMKVLAMKVLA\n", False)):
                proteins.write_text(text, encoding="ascii")
                with self.subTest(text=text), self.assertRaises(EngineError if too_few else Started) as told:
                    adapter.build_index(proteins=proteins, prefix=Path(folder) / "indices" / "part0002", log_prefix=Path(folder) / "log")
                if too_few:
                    self.assertRegex(str(told.exception), r"part0002\.faa.*fewer parts")


@unittest.skipUnless(sys.platform.startswith("linux"), "the nr builder runs on Linux")
class NrBuilderTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.work = Path(self.folder.name)

    def test_files_on_another_disk_give_no_room_on_the_disk_of_the_databases(self):
        """With --work on another disk the check before the build counted the FASTA there as room to come here."""
        import build_nr_euk
        here = self.work / "nr_euk.faa"
        here.write_bytes(b">a_1\nMKV\n")
        self.assertTrue(build_nr_euk.beside(here, self.work))
        self.assertFalse(build_nr_euk.beside(self.work / "not there", self.work))
        self.assertFalse(build_nr_euk.beside(Path("/proc/self/status"), self.work))  # another file system
        self.assertFalse(build_nr_euk.beside(here, Path("/proc/self")))

    def test_a_program_that_ignores_a_full_disk_does_not_end_well(self):
        import build_nr_euk
        many = [sys.executable, "-c", "import sys; [sys.stdout.write('x' * 1000 + '\\n') for _ in range(3000)]"]
        target = self.work / "out.faa"
        build_nr_euk.written_by(many, target, None)
        self.assertEqual(target.stat().st_size, 3_003_000)
        with self.assertRaisesRegex(OSError, "No space left"):
            build_nr_euk.written_by(many, Path("/dev/full"), None)
        with self.assertRaisesRegex(RuntimeError, r"Command failed \(3\)"):
            build_nr_euk.written_by([sys.executable, "-c", "import sys; print(1); sys.exit(3)"], target, None)

    def test_a_fasta_of_someone_else_in_the_work_folder_is_not_touched(self):
        import build_nr_euk
        foreign = self.work / "kaiju_db_nr_euk.faa"  # the name kaiju-makedb gives its own file
        foreign.write_bytes(b">a_1\nACDE\n")
        with self.assertRaisesRegex(SystemExit, "no build of MetaPool wrote it"):
            build_nr_euk.Prepared(self.work)
        self.assertEqual(foreign.read_bytes(), b">a_1\nACDE\n")
        self.assertFalse((self.work / "state.json").exists())
        foreign.unlink()
        prepared = build_nr_euk.Prepared(self.work)  # a new build: its state is there before its first protein
        self.assertTrue((self.work / "state.json").is_file())
        (self.work / "volume.faa").write_bytes(b">b_2\nACDEF\n>c_3\n\n")
        prepared.append(self.work / "volume.faa")  # stopped before save(): the next run undoes it
        self.assertGreater(foreign.stat().st_size, 0)
        again = build_nr_euk.Prepared(self.work)
        self.assertEqual((foreign.stat().st_size, again.state["records"]), (0, 0))
        again.append(self.work / "volume.faa")
        again.save()
        self.assertEqual((build_nr_euk.Prepared(self.work).state["records"], foreign.read_bytes()), (1, b">b_2\nACDEF\n"))


if __name__ == "__main__":
    unittest.main()
