"""The disk-saving build publishes what the ordinary builder publishes."""
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from metapool.database.format import OWN_LETTERS
from metapool.database.lean_build import (build_database_lean, disk_need_bytes, lean_staging,
                                           searchable_in_parts)
from metapool.database.manager import build_database, prepared_records, split_prepared, verify_protein_pack
from metapool.engines.kaiju.registry import EngineError, EngineRegistry, sha256_file
from metapool.results import residue_codec as codec
from metapool.results.packed_reference import PACKED, PLAIN, restore_prepared_fasta, write_part_fasta

PROTEINS = (b">a_10\nACDEFGHIK\n>b_20\nWY\n>c_10\nMNPQRST\n>d_20\nAC\n>a_10\nACDEFGHIK\n"
            b">e_10\nVVVVVVVVVVVV\n>f_20\nKL\n")


class LeanBuildTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.nodes = self.root / "nodes.dmp"
        self.nodes.write_text("1\t|\t1\t|\n10\t|\t1\t|\n20\t|\t1\t|\n", encoding="utf-8")
        self.names = self.root / "names.dmp"
        self.names.write_text("1\t|\troot\t|\t\t|\tscientific name\t|\n", encoding="utf-8")
        self.proteins = self.root / "reference.faa"
        self.proteins.write_bytes(PROTEINS)
        folder = self.root / "engines" / "test"
        folder.mkdir(parents=True)
        (folder / "kaiju").write_bytes(b"fixture binary")
        data = {"schema_version": 1, "engine_name": "kaiju", "build_id": "test", "upstream_version": "1.10.3",
                "upstream_commit": "a" * 40, "build_kind": "upstream", "patchset": None,
                "platform": "linux", "adapter_protocol": "kaiju-dna-v1", "index_format": "kaiju-native-LP64-le-v1.10.3",
                "executables": {"kaiju": {"path": "kaiju", "sha256": sha256_file(folder / "kaiju")}}}
        (folder / "engine.json").write_text(json.dumps(data), encoding="utf-8")
        self.engine = EngineRegistry(folder.parent).pin("test")
        self.calls, self.fail_on, self.threads = [], set(), []
        owner = self

        class HeaderOnlyBuilder:
            """Index = header of the records plus the SHA-256 of the FASTA it read."""
            def __init__(self, *_):
                pass

            def build_index(self, *, proteins, prefix, after_mkbwt=None, threads=1, **_):
                owner.calls.append(Path(prefix).name)
                owner.threads.append(threads)
                if Path(prefix).name in owner.fail_on:
                    owner.fail_on.discard(Path(prefix).name)
                    raise EngineError("kaiju-mkbwt failed")
                records = list(prepared_records(proteins))
                digest = bytes.fromhex(sha256_file(proteins))
                if after_mkbwt is not None:
                    after_mkbwt()
                    owner.assertFalse(Path(proteins).exists())
                index = Path(str(prefix) + ".fmi")
                index.parent.mkdir(parents=True, exist_ok=True)
                index.write_bytes(struct.pack("<qii", sum(r[3] for r in records) + len(records), len(records), 22)
                                  + OWN_LETTERS + digest)
                return index
        self.builder = HeaderOnlyBuilder

    def regular(self):
        with patch("metapool.database.lean_build.KaijuAdapter", self.builder):
            return build_database(self.engine, self.proteins, self.nodes, self.root / "regular" / "db-v1",
                                  "db-v1", 3, names=self.names)

    def lean(self, **kwargs):
        with patch("metapool.database.lean_build.KaijuAdapter", self.builder):
            return build_database_lean(self.engine, self.proteins, self.nodes, self.root / "lean" / "db-v1",
                                       "db-v1", 3, names=self.names, **kwargs)

    def lean_plain(self):
        """A plain-residue lean build (the format of earlier versions) beside the others."""
        with patch("metapool.database.lean_build.KaijuAdapter", self.builder):
            return build_database_lean(self.engine, self.proteins, self.nodes, self.root / "plain" / "db-v1",
                                       "db-v1", 3, names=self.names, residue_encoding=PLAIN)

    @staticmethod
    def content(package):
        data = json.loads((package / "database.json").read_text(encoding="utf-8"))
        files = {path.relative_to(package).as_posix(): sha256_file(path)
                 for folder in ("indices", "proteins") for path in sorted((package / folder).iterdir())}
        return data["parts"], data["record_count"], data["protein_residues"], data["protein_pack"], files

    def test_publishes_the_same_parts_indexes_and_pack_as_the_ordinary_builder(self):
        regular = self.regular()
        lean = self.lean()
        self.assertEqual(self.content(lean), self.content(regular))
        data = json.loads((lean / "database.json").read_text(encoding="utf-8"))
        self.assertEqual(data["provenance"]["build_mode"], "lean-v1")
        self.assertFalse(data["provenance"]["source_released_after_split"])
        self.assertFalse((lean / "prepared").exists())
        self.assertFalse((lean / "lean_state.json").exists())
        self.assertEqual(verify_protein_pack(lean, self.proteins), {"records": 7, "residues": 43})
        self.assertFalse(lean_staging(lean).exists())

    def test_released_source_is_written_again_from_the_pack(self):
        original = sha256_file(self.proteins)
        lean = self.lean(release_source=True)
        self.assertFalse(self.proteins.exists())
        data = json.loads((lean / "database.json").read_text(encoding="utf-8"))
        self.assertTrue(data["provenance"]["source_released_after_split"])
        restored = restore_prepared_fasta(lean / "proteins", [p["id"] for p in data["parts"]], self.root / "back.faa")
        self.assertEqual((restored["sha256"], restored["records"]), (original, 7))
        self.assertEqual((self.root / "back.faa").read_bytes(), PROTEINS)

    def test_part_files_from_the_pack_equal_the_ordinary_split(self):
        ordinary = split_prepared(self.proteins, self.nodes, self.root / "ordinary", 3, pack=self.root / "pack1")
        lean = split_prepared(self.proteins, self.nodes, self.root / "lean", 3, pack=self.root / "pack2",
                              part_files=False)
        self.assertEqual(lean["parts"], ordinary["parts"])
        self.assertEqual(list((self.root / "lean").iterdir()), [])
        for part in ordinary["parts"]:
            written = write_part_fasta(self.root / "pack2", part["id"], self.root / "again.faa")
            self.assertEqual(written["sha256"], part["prepared_sha256"])
            self.assertEqual((self.root / "again.faa").read_bytes(),
                             (self.root / "ordinary" / part["prepared"]).read_bytes())

    def test_records_the_pack_cannot_give_back_are_refused(self):
        for proteins in (b">a_10 description\nACDE\n>b_20\nWY\n>c_10\nAC\n",  # description
                         b">a_10\nACDE\n>b_20\nwy\n>c_10\nAC\n",               # lower case
                         b">a_10\nAC\nDE\n>b_20\nWY\n>c_10\nAC\n",             # two lines
                         b">a_10\nACXE\n>b_20\nWY\n>c_10\nAC\n"):              # outside the 20
            with self.subTest(proteins=proteins):
                self.proteins.write_bytes(proteins)
                with self.assertRaises(EngineError):
                    self.lean()
                self.assertFalse((self.root / "lean" / "db-v1").exists())
                self.assertTrue(self.proteins.exists())
                staging = lean_staging(self.root / "lean" / "db-v1")
                self.assertFalse((staging / "proteins").exists())
                self.assertFalse((staging / "database.json").exists())

    def test_an_interrupted_build_continues_without_building_finished_parts_again(self):
        regular = self.regular()
        self.calls.clear()
        self.fail_on = {"part0002"}
        with self.assertRaisesRegex(EngineError, "continues it"):
            self.lean(release_source=True)
        self.assertEqual(self.calls, ["part0001", "part0002"])
        self.assertFalse(self.proteins.exists())  # released after the split; the pack is kept
        staging = lean_staging(self.root / "lean" / "db-v1")
        self.assertTrue((staging / "lean_state.json").exists())
        self.assertFalse(list(staging.glob("prepared/*.faa")))
        self.calls.clear()
        lean = self.lean(release_source=True)
        self.assertEqual(self.calls, ["part0002", "part0003"])
        self.assertEqual(self.content(lean), self.content(regular))

    def test_a_refused_package_is_kept_for_a_later_run(self):
        def refuse(root, manifest):
            raise RuntimeError("probe failed")
        with self.assertRaisesRegex(EngineError, "probe failed"):
            self.lean(before_publication=refuse)
        self.assertFalse((self.root / "lean" / "db-v1").exists())
        self.calls.clear()
        lean = self.lean()
        self.assertEqual(self.calls, [])
        self.assertTrue((lean / "database.json").exists())

    def test_a_failed_publication_keeps_the_state_and_a_later_run_publishes(self):
        with patch("metapool.database.lean_build.publish_directory", side_effect=OSError("disk went away")):
            with self.assertRaisesRegex(EngineError, "disk went away"):
                self.lean()
        staging = lean_staging(self.root / "lean" / "db-v1")
        self.assertTrue((staging / "lean_state.json").exists())  # never removed before the rename
        self.calls.clear()
        lean = self.lean()
        self.assertEqual(self.calls, [])
        self.assertFalse((lean / "lean_state.json").exists())
        self.assertTrue((lean / "database.json").exists())

    def test_unexpected_counts_stop_before_the_source_is_released(self):
        with self.assertRaisesRegex(EngineError, "incomplete or damaged"):
            self.lean(release_source=True, expected_counts=(8, 43))
        self.assertTrue(self.proteins.exists())
        self.assertEqual(self.calls, [])
        self.assertFalse((lean_staging(self.root / "lean" / "db-v1") / "proteins").exists())
        lean = self.lean(release_source=True, expected_counts=(7, 43))
        self.assertFalse(self.proteins.exists())
        self.assertTrue((lean / "database.json").exists())

    def test_staging_of_another_build_is_not_reused(self):
        self.fail_on = {"part0001"}
        with self.assertRaises(EngineError):
            self.lean()
        with patch("metapool.database.lean_build.KaijuAdapter", self.builder):
            with self.assertRaisesRegex(EngineError, "another build"):
                build_database_lean(self.engine, self.proteins, self.nodes, self.root / "lean" / "db-v1",
                                    "db-v1", 2, names=self.names)

    def test_the_proteins_of_an_earlier_run_are_not_taken_for_other_ones(self):
        """The same ID, taxonomy and number of parts, but another FASTA: the packed proteins in the staging are not its."""
        self.fail_on = {"part0002"}
        with self.assertRaises(EngineError):
            self.lean()
        staging = lean_staging(self.root / "lean" / "db-v1")
        state = (staging / "lean_state.json").read_bytes()
        for other in (PROTEINS.replace(b"M", b"K", 1), PROTEINS + b">more_10\nMKV\n"):    # as long as it, and longer
            self.proteins.write_bytes(other)
            for release in (False, True):
                with self.subTest(size=len(other), release=release), self.assertRaisesRegex(EngineError, "of other proteins"):
                    self.lean(release_source=release)
                self.assertEqual(self.proteins.read_bytes(), other)
        self.assertEqual((staging / "lean_state.json").read_bytes(), state)
        self.assertFalse((self.root / "lean" / "db-v1").exists())
        self.proteins.write_bytes(PROTEINS)
        regular = self.regular()
        self.calls.clear()
        self.assertEqual(self.content(self.lean(release_source=True)), self.content(regular))
        self.assertEqual(self.calls, ["part0002", "part0003"])
        self.assertFalse(self.proteins.exists())

    def test_one_builder_per_database(self):
        from metapool.runtime.store import exclusive_file
        folder = self.root / "regular"
        folder.mkdir()
        with exclusive_file(folder / ".db-v1.building.lock"):
            with self.assertRaisesRegex(EngineError, "The database db-v1 is being built already"):
                self.regular()
            self.assertEqual([path.name for path in folder.iterdir()], [".db-v1.building.lock"])
        self.assertTrue((self.regular() / "database.json").is_file())      # the lock went with its owner

    def test_a_damaged_finished_index_is_built_again_alone(self):
        regular = self.regular()
        self.fail_on = {"part0003"}
        with self.assertRaises(EngineError):
            self.lean()
        index = lean_staging(self.root / "lean" / "db-v1") / "indices" / "part0001.fmi"
        data = bytearray(index.read_bytes())
        data[-1] ^= 1  # same size, other bytes: what a power cut can leave
        index.write_bytes(bytes(data))
        self.calls.clear()
        lean = self.lean()
        self.assertEqual(self.calls, ["part0001", "part0003"])
        self.assertEqual(self.content(lean), self.content(regular))

    def test_a_damaged_pack_of_an_earlier_run_is_refused(self):
        self.fail_on = {"part0002"}
        with self.assertRaises(EngineError):
            self.lean()
        # 13-bit residues by default; one changed bit is another letter
        seq = lean_staging(self.root / "lean" / "db-v1") / "proteins" / "part0001.r13"
        data = bytearray(seq.read_bytes())
        data[0] ^= 1
        seq.write_bytes(bytes(data))
        with self.assertRaisesRegex(EngineError, "damaged"):
            self.lean()

    def test_disk_need(self):
        need = disk_need_bytes(272_000_000_000, 700_000_000, 4)
        self.assertAlmostEqual(need["published"] / 1e9, 272 + 39.2 + 391.7, places=0)
        self.assertLess(need["peak"] / 1e9, 900)


    # --- 13-bit residues (packed proteins v2) -----------------------------
    def test_packed_residues_give_the_same_parts_indexes_and_proteins(self):
        regular = self.regular()
        plain_lean = self.lean_plain()  # before the source is released below
        lean = self.lean(residue_encoding=PACKED, release_source=True)
        parts, records, residues, _, files = self.content(lean)
        expected = self.content(regular)
        self.assertEqual((parts, records, residues), expected[:3])
        self.assertEqual({k: v for k, v in files.items() if k.startswith("indices/")},
                         {k: v for k, v in expected[4].items() if k.startswith("indices/")})
        self.assertEqual(sorted(k for k in files if k.endswith(".r13")),
                         [f"proteins/part000{i}.r13" for i in (1, 2, 3)])
        self.assertFalse(any(k.endswith(".seq") for k in files))
        data = json.loads((lean / "database.json").read_text(encoding="utf-8"))
        self.assertEqual(data["provenance"]["residue_encoding"], PACKED)
        pack = json.loads((lean / "proteins" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual((pack["kind"], pack["residue_encoding"]), ("metapool-packed-protein-reference-v2", PACKED))
        for part in data["parts"]:  # each .r13 is the 13-bit form of the plain .seq; the
            # ordinary build writes the same .r13 (13-bit is its default too)
            plain = (plain_lean / "proteins" / f"{part['id']}.seq").read_bytes()
            self.assertEqual((lean / "proteins" / f"{part['id']}.r13").read_bytes(), codec.encode(plain))
            self.assertEqual((regular / "proteins" / f"{part['id']}.r13").read_bytes(), codec.encode(plain))
        restored = restore_prepared_fasta(lean / "proteins", [p["id"] for p in data["parts"]], self.root / "back.faa")
        self.assertEqual(restored["records"], 7)
        self.assertEqual((self.root / "back.faa").read_bytes(), PROTEINS)
        self.assertEqual(verify_protein_pack(lean, self.root / "back.faa"), {"records": 7, "residues": 43})

    def test_a_staging_of_the_other_encoding_is_not_reused(self):
        self.fail_on = {"part0002"}
        with self.assertRaises(EngineError):
            self.lean(residue_encoding=PLAIN)  # a staging of an earlier version
        with self.assertRaisesRegex(EngineError, "residue encoding"):
            self.lean(residue_encoding=PACKED)

    def test_interrupted_packed_build_continues(self):
        self.fail_on = {"part0003"}
        with self.assertRaises(EngineError):
            self.lean(residue_encoding=PACKED)
        self.calls.clear()
        lean = self.lean(residue_encoding=PACKED)
        self.assertEqual(self.calls, ["part0003"])
        self.assertTrue((lean / "proteins" / "part0001.r13").is_file())

    def test_disk_need_with_packed_residues(self):
        letters, records = 388_989_394_271, 1_087_155_197  # nr_euk of 2026-11-04
        plain = disk_need_bytes(letters, records, 6)
        packed = disk_need_bytes(letters, records, 6, PACKED)
        self.assertAlmostEqual((plain["pack"] - packed["pack"]) / 1e9, letters * 11 / 24 / 1e9, places=0)
        self.assertLess(packed["published"] / 1e9, 840)
        self.assertLess(packed["peak"] / 1e9, 920)

    def test_mkbwt_threads_follow_the_memory_and_are_recorded(self):
        """Before each mkbwt the threads are lowered to fit the memory available now."""
        messages = []
        with patch("metapool.database.lean_build.mkbwt_threads", lambda *args, **kwargs: (2, 123)):
            package = self.lean(threads=6, available_memory=lambda: 64 * 1024 ** 3, on_progress=messages.append)
        self.assertEqual(self.threads, [2, 2, 2])
        self.assertTrue(any("6 threads would need more memory" in message and "using 2 threads" in message
                            for message in messages))
        provenance = json.loads((package / "database.json").read_text(encoding="utf-8"))["provenance"]
        self.assertEqual(provenance["builder_threads"], 6)
        self.assertEqual(provenance["mkbwt_threads_by_part"], {"part0001": 2, "part0002": 2, "part0003": 2})
        # with room for every thread the requested number is used
        self.threads.clear()
        with patch("metapool.database.lean_build.KaijuAdapter", self.builder):
            build_database_lean(self.engine, self.proteins, self.nodes, self.root / "roomy" / "db-v1", "db-v1", 3,
                                names=self.names, threads=6, available_memory=lambda: 64 * 1024 ** 3)
        self.assertEqual(self.threads, [6, 6, 6])

    def test_too_little_memory_stops_before_the_index_and_keeps_the_staging(self):
        with patch("metapool.database.sizing.mkbwt_peak_bytes", lambda *args: 3 * 1024 ** 3), \
                self.assertRaisesRegex(EngineError, "even with one thread.*more parts"):
            self.lean(threads=4, available_memory=lambda: 4 * 1024 ** 3)  # half of it is the reserve
        self.assertEqual(self.calls, [])  # no kaiju-mkbwt was started
        staging = lean_staging(self.root / "lean" / "db-v1")
        self.assertTrue((staging / "lean_state.json").exists())
        self.assertFalse(any((staging / "prepared").glob("*.faa")))
        package = self.lean(threads=4, available_memory=lambda: 64 * 1024 ** 3)  # more memory: it continues
        self.assertEqual(self.threads, [4, 4, 4])
        self.assertTrue((package / "README.txt").is_file())

    def test_a_small_database_is_built_on_a_small_computer(self):
        """The reserve of 4 GiB was more than the Linux of an 8 GB PC has, and nothing was built there."""
        package = self.lean(threads=4, available_memory=lambda: int(3.3 * 1024 ** 3), memory_budget_mb=1024)
        self.assertEqual(self.threads, [4, 4, 4])
        self.assertTrue((package / "database.json").is_file())

    def test_a_memory_budget_caps_the_build_and_the_reserve_does_not_take_it(self):
        """The window's default Kaiju memory limit (4 GiB) and install_tiny's 1 GiB built no index before;
        a budget's room keeps a margin for the forecast's error, not the 4 GiB reserve."""
        messages = []
        for budget in (1024, 4096):
            self.threads.clear()
            with patch("metapool.database.lean_build.KaijuAdapter", self.builder):
                package = build_database_lean(self.engine, self.proteins, self.nodes, self.root / f"b{budget}" / "db-v1",
                                              "db-v1", 3, names=self.names, threads=4, memory_budget_mb=budget,
                                              available_memory=lambda: 64 * 1024 ** 3, on_progress=messages.append)
            self.assertEqual(self.threads, [4, 4, 4], budget)
            manifest = json.loads((package / "database.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["provenance"]["builder_memory_budget_mb"], budget)
            # the room shown is the budget less its overhead, over the margin: 0.6 GiB of 1 GiB, 2.6 GiB of 4 GiB
            room = (budget - 64) / 1.5 / 1024
            self.assertTrue(any(f"(4 threads, forecast ~0.0 GiB of {room:.1f} GiB)" in message
                                for message in messages), messages)
        # a part whose one thread does not fit the budget is refused before its mkbwt, the limit named
        self.calls.clear()
        with patch("metapool.database.sizing.mkbwt_peak_bytes", lambda *args: 200 * 1024 ** 2), \
                self.assertRaisesRegex(EngineError, r"part0001 \([\d,]+ letters\) needs a Kaiju memory limit of at "
                                                    r"least 0\.4 GiB even with one thread \(a forecast of ~0\.2 GiB "
                                                    r"and a margin for its error\), not 0\.1 GiB\. Raise the Kaiju "
                                                    r"memory limit or build the database in more parts"):
            self.lean(threads=4, memory_budget_mb=128, available_memory=lambda: 64 * 1024 ** 3)
        self.assertEqual(self.calls, [])


class SearchableInPartsTests(unittest.TestCase):
    """A pack the search itself would refuse ends the build before the indexes are made."""

    def manifest(self, **facts) -> Path:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / "manifest.json"
        path.write_text(json.dumps({"max_protein_residues": 1024 * 1024, "max_record_bytes": 4 * 1024 * 1024,
                                    "max_taxonomy_depth": 4096, **facts}), encoding="utf-8")
        return path

    def test_the_bounds_of_the_search_are_kept_to(self):
        searchable_in_parts(self.manifest())       # exactly the bounds: the search reads such a pack
        searchable_in_parts(self.manifest(max_protein_residues=20, max_taxonomy_depth=0))
        for name, value in (("max_protein_residues", 1024 * 1024 + 1), ("max_record_bytes", 4 * 1024 * 1024 + 1),
                            ("max_taxonomy_depth", 4097)):
            with self.assertRaisesRegex(EngineError, f"{name} is .*above the"):
                searchable_in_parts(self.manifest(**{name: value}))


if __name__ == "__main__":
    unittest.main()
