"""No database part in the window where Kaiju 1.10.3 counts the last letter wrongly (format.kaiju_end_of_bwt_error).

The split keeps its v1 rule unless v1 leaves a part's BWT length L (letters + one separator per protein) in the
window; then it splits again by v2, which never lets a record land a part there. A part still in the window, or one
left empty, refuses the split; admission (DatabaseCatalog.pin) refuses such a part of any database."""
import importlib.util
import json
from pathlib import Path
import random
import struct
import sys
import tempfile
import unittest
from unittest import mock

from metapool.database import manager
from metapool.database.catalog import DatabaseCatalog
from metapool.database.format import OWN_LETTERS, end_of_bwt_report, kaiju_end_of_bwt_error
from metapool.database.lean_build import lean_staging
from metapool.database.manager import PARTITION_V1, PARTITION_V2, _choose_part, split_prepared
from metapool.engines.kaiju.registry import EngineError, EngineRegistry, sha256_file
from metapool.results.packed_reference import PackWriter, restore_prepared_fasta, write_part_fasta

from test_lean_build import LeanBuildTests

ROOT = Path(__file__).resolve().parents[2]
AMINO = "ACDEFGHIKLMNPQRSTVWY"


def protein(name: str, taxid: int, length: int, seed: int) -> bytes:
    rng = random.Random(seed)
    return f">{name}_{taxid}\n".encode() + "".join(rng.choices(AMINO, k=length)).encode() + b"\n"


# Two parts. v1: a -> part0 (L 100,200), b -> part1 (L 99,999), c -> part1 (L 130,999: mod 65536 = 65,463, in the
# window). v2: c -> part0 instead (L 131,200: mod 128), part1 stays at 99,999.
SHIFTED = (("a", 100_199), ("b", 99_998), ("c", 30_999))


class ChoosePartTests(unittest.TestCase):
    def test_v1_is_the_smallest_total_and_v2_passes_by_a_landing_in_the_window(self):
        residues, records = [100_199, 99_998], [1, 1]
        self.assertEqual(_choose_part(residues, records, 30_999, PARTITION_V1), 1)
        self.assertTrue(kaiju_end_of_bwt_error(99_998 + 1 + 30_999 + 1))
        self.assertEqual(_choose_part(residues, records, 30_999, PARTITION_V2), 0)
        # outside the window v2 is v1, ties included (the lowest number)
        self.assertEqual(_choose_part([5, 5, 5], [1, 1, 1], 10, PARTITION_V2), 0)
        # no part can take it outside the window: the v1 part
        self.assertEqual(_choose_part([0, 0], [0, 0], 130_999, PARTITION_V2), 0)
        with self.assertRaisesRegex(ValueError, "Unknown partition rule"):
            _choose_part(residues, records, 30_999, "another")

    def test_v2_lands_a_part_in_the_window_only_when_every_part_would_land_there(self):
        rng = random.Random(128)
        landed = forced = 0
        for parts in (2, 3, 5):
            residues, records = [0] * parts, [0] * parts
            for _ in range(20_000):
                length = rng.randrange(1, 4_000)
                part = _choose_part(residues, records, length, PARTITION_V2)
                landed += kaiju_end_of_bwt_error(residues[part] + records[part] + length + 1)
                if all(kaiju_end_of_bwt_error(residues[i] + records[i] + length + 1) for i in range(parts)):
                    forced += 1
                    self.assertEqual(part, _choose_part(residues, records, length, PARTITION_V1))
                residues[part] += length
                records[part] += 1
        self.assertEqual(landed, forced)  # v1 would land in the window about once in 508 records


class SplitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.nodes = self.root / "nodes.dmp"
        self.nodes.write_text("1\t|\t1\t|\n10\t|\t1\t|\n20\t|\t1\t|\n", encoding="utf-8")
        self.fasta = self.root / "proteins.faa"

    def write(self, records) -> bytes:
        data = b"".join(protein(name, 10 if n % 2 else 20, length, n) for n, (name, length) in enumerate(records))
        self.fasta.write_bytes(data)
        return data

    def test_v1_left_a_part_in_the_window_so_the_split_is_v2_with_every_protein_once(self):
        data = self.write(SHIFTED)
        lines = []
        fast = split_prepared(self.fasta, self.nodes, self.root / "f", 2, pack=self.root / "fp", part_files=False,
                              on_progress=lines.append)
        ordinary = split_prepared(self.fasta, self.nodes, self.root / "o", 2, pack=self.root / "op")
        for result in (fast, ordinary):
            self.assertEqual(result["partition_rule"], PARTITION_V2)
            self.assertEqual([(p["record_count"], p["protein_residues"]) for p in result["parts"]],
                             [(2, 100_199 + 30_999), (1, 99_998)])
            self.assertEqual(end_of_bwt_report(result["parts"])["parts_in_window"], [])
        self.assertEqual(fast["parts"], ordinary["parts"])
        self.assertEqual(len(lines), 1)
        self.assertIn("splitting the proteins again", lines[0])
        # the part files from the pack hold each part's records in file order, and the whole file comes back
        for part in fast["parts"]:
            written = write_part_fasta(self.root / "fp", part["id"], self.root / f"{part['id']}.faa")
            self.assertEqual((written["sha256"], written["records"]), (part["prepared_sha256"], part["record_count"]))
            self.assertEqual((self.root / f"{part['id']}.faa").read_bytes(), (self.root / "o" / part["prepared"]).read_bytes())
        restored = restore_prepared_fasta(self.root / "fp", [p["id"] for p in fast["parts"]], self.root / "back.faa")
        self.assertEqual((self.root / "back.faa").read_bytes(), data)
        self.assertEqual(restored["records"], 3)

    def test_outside_the_window_the_split_stays_v1(self):
        self.write((("a", 1_000), ("b", 2_000), ("c", 3_000)))
        result = split_prepared(self.fasta, self.nodes, self.root / "f", 2, pack=self.root / "fp", part_files=False)
        self.assertEqual(result["partition_rule"], PARTITION_V1)

    def test_the_native_split_does_v1_only_and_the_second_split_is_the_python(self):
        self.write(SHIFTED)
        calls = []

        def native(prepared, taxonomy, writer, part_ids, tool, check, source_hash):
            calls.append(tool)  # stands in for mppack: the Python's v1 into the same files
            return manager._split_canonical(prepared, taxonomy, writer, part_ids, check)
        with mock.patch.object(manager, "_split_native", native):
            result = split_prepared(self.fasta, self.nodes, self.root / "f", 2, pack=self.root / "fp",
                                    part_files=False, pack_tool=Path("mppack"))
        self.assertEqual(calls, [Path("mppack")])
        self.assertEqual((result["partition_rule"], result["split_tool"]), (PARTITION_V2, None))

    def test_one_part_whose_whole_index_is_in_the_window_is_refused(self):
        self.write((("a", 130_999),))  # L = 131,000
        with self.assertRaisesRegex(ValueError, r"one Kaiju index have BWT length 131,000 .*2 or more parts"):
            split_prepared(self.fasta, self.nodes, self.root / "f", 1, pack=self.root / "fp", part_files=False)
        self.assertFalse((self.root / "f").exists() or (self.root / "fp").exists())

    def test_a_part_left_in_the_window_by_either_rule_is_refused(self):
        # a lands part0 at 131,000 whatever the rule (part1 would be the same); b then goes to part1
        self.write((("a", 130_999), ("b", 999)))
        with self.assertRaisesRegex(ValueError, r"Part part0001 would have a Kaiju BWT length of 131,000 .*another part"):
            split_prepared(self.fasta, self.nodes, self.root / "f", 2, pack=self.root / "fp", part_files=False)
        self.assertFalse((self.root / "f").exists() or (self.root / "fp").exists())

    def test_the_records_held_for_many_parts_stay_bounded_and_the_pack_is_the_same(self):
        # 16 MiB of records a part was ~8 GiB at 256 parts, and the second split runs in
        # this Python even with mppack installed; all parts together now hold _SPLIT_BUFFER_BYTES (plus a record a
        # part), written in more pieces into the same files
        self.write([(f"p{n}", 200 + n % 50) for n in range(400)])
        once = split_prepared(self.fasta, self.nodes, self.root / "a", 8, pack=self.root / "ap", part_files=False)
        pieces, extend = [], PackWriter.extend

        def counted(writer, part, records, residues, names_bytes, **data):
            pieces.append(len(data["seq"]))
            return extend(writer, part, records, residues, names_bytes, **data)
        with mock.patch.object(manager, "_SPLIT_BUFFER_BYTES", 8 * 1024), \
                mock.patch.object(PackWriter, "extend", counted):
            small = split_prepared(self.fasta, self.nodes, self.root / "b", 8, pack=self.root / "bp", part_files=False)
        self.assertEqual(small["parts"], once["parts"])
        self.assertGreater(len(pieces), 3 * 8)  # every part written before the end
        self.assertLess(max(pieces), 1024 + 249)  # a part's 1 KiB and the record that filled it
        names = sorted(path.name for path in (self.root / "ap").iterdir())
        self.assertEqual(names, sorted(path.name for path in (self.root / "bp").iterdir()))
        for name in names:
            self.assertEqual((self.root / "bp" / name).read_bytes(), (self.root / "ap" / name).read_bytes(), name)

    def test_a_part_v2_leaves_empty_is_refused(self):
        # v1: 131,000 and 131,000, both in the window; v2 puts b beside a (262,000: mod 65,392) and part1 is empty
        self.write((("a", 130_999), ("b", 130_999)))
        with self.assertRaisesRegex(ValueError, "Part part0002 would hold no protein"):
            split_prepared(self.fasta, self.nodes, self.root / "f", 2, pack=self.root / "fp", part_files=False)
        self.assertFalse((self.root / "f").exists() or (self.root / "fp").exists())


class LeanBuildWindowTests(unittest.TestCase):
    setUp = LeanBuildTests.setUp
    lean = LeanBuildTests.lean

    def test_the_published_database_says_its_lengths_and_the_whole_index(self):
        self.proteins.write_bytes(b"".join(protein(name, 10, length, n) for n, (name, length) in enumerate(SHIFTED)))
        # three parts as lean() builds: a, b, c each alone; then the whole index (231,199) is outside the window
        package = self.lean()
        data = json.loads((package / "database.json").read_text(encoding="utf-8"))
        report = data["kaiju_end_of_bwt"]
        self.assertEqual(report["whole_index_bwt_length"], 100_199 + 99_998 + 30_999 + 3)
        self.assertFalse(report["whole_index_in_window"])
        self.assertEqual(report["parts_in_window"], [])
        self.assertEqual(sorted(report["part_bwt_lengths"].values()), [31_000, 99_999, 100_200])
        self.assertEqual(len(data["equivalence"]["known_limitations"]), 2)

    def test_a_whole_index_in_the_window_is_said_in_the_description(self):
        # each part alone is in the first 2^16 block (L 65,493, 65,493, 65,494), the whole index L is 196,480
        lengths = (65_492, 65_492, 65_493)
        self.proteins.write_bytes(b"".join(protein(f"p{n}", 10, length, n) for n, length in enumerate(lengths)))
        progress = []
        package = self.lean(on_progress=progress.append)
        data = json.loads((package / "database.json").read_text(encoding="utf-8"))
        self.assertEqual(data["kaiju_end_of_bwt"]["whole_index_bwt_length"], 196_480)
        self.assertTrue(data["kaiju_end_of_bwt"]["whole_index_in_window"])
        self.assertIn("not a correct reference", data["equivalence"]["known_limitations"][-1])
        self.assertTrue(any("one whole Kaiju index of these proteins" in line for line in progress))

    def test_a_split_staged_by_an_earlier_version_in_the_window_stops_before_any_index(self):
        self.proteins.write_bytes(b"".join(protein(f"p{n}", 10, 50, n) for n in range(6)))
        self.fail_on.add("part0001")  # the first run stops at its first index, the split staged
        with self.assertRaises(EngineError):
            self.lean()
        staging = lean_staging(self.root / "lean" / "db-v1")
        state = json.loads((staging / "lean_state.json").read_text(encoding="utf-8"))
        state["split"]["parts"][0]["protein_residues"] = 130_998  # as if an older split had left it there
        state["split"]["parts"][0]["record_count"] = 2
        (staging / "lean_state.json").write_text(json.dumps(state), encoding="utf-8")
        self.calls.clear()
        with self.assertRaisesRegex(EngineError, r"part0001 has a Kaiju index of BWT length 131,000.*earlier version"):
            self.lean()
        self.assertEqual(self.calls, [])

    def test_a_removed_fasta_and_a_built_index_do_not_pass_a_staged_split_in_the_window(self):
        # the test above stops at the first index, before the FASTA is removed
        self.proteins.write_bytes(b"".join(protein(f"p{n}", 10, 50, n) for n in range(6)))
        self.fail_on.add("part0002")  # part0001 is built and the FASTA removed, then the run stops
        with self.assertRaises(EngineError):
            self.lean(release_source=True)
        staging = lean_staging(self.root / "lean" / "db-v1")
        state = json.loads((staging / "lean_state.json").read_text(encoding="utf-8"))
        self.assertFalse(self.proteins.exists())
        self.assertEqual((state.get("source_released"), sorted(state["parts_done"])), (True, ["part0001"]))
        state["split"]["parts"][0]["protein_residues"] = 130_998  # the built part, as if an older split had left it
        state["split"]["parts"][0]["record_count"] = 2
        (staging / "lean_state.json").write_text(json.dumps(state), encoding="utf-8")
        self.calls.clear()
        with self.assertRaisesRegex(EngineError, r"part0001 has a Kaiju index of BWT length 131,000.*earlier version"):
            self.lean(release_source=True)
        self.assertEqual(self.calls, [])


class AdmissionTests(unittest.TestCase):
    setUp = LeanBuildTests.setUp

    def package(self, lengths, index_format=None):
        package = self.root / "package"
        (package / "indices").mkdir(parents=True)
        (package / "nodes.dmp").write_bytes(self.nodes.read_bytes())
        parts = []
        for number, length in enumerate(lengths, 1):
            index = package / "indices" / f"part{number:04d}.fmi"
            index.write_bytes(struct.pack("<qii", length, 2, 22) + OWN_LETTERS)
            parts.append({"id": f"part{number:04d}", "index": f"indices/{index.name}", "sha256": sha256_file(index),
                          "record_count": 2, "protein_residues": length - 2})
        manifest = {"schema_version": 1, "db_id": "db-v1", "ready": True,
                    "index_format": index_format or self.engine.index_format,
                    "taxonomy": {"path": "nodes.dmp", "sha256": sha256_file(package / "nodes.dmp")},
                    "parts": parts, "record_count": 2 * len(lengths), "protein_residues": sum(lengths) - 2 * len(lengths)}
        (package / "database.json").write_text(json.dumps(manifest), encoding="utf-8")
        return package

    def test_a_part_in_the_window_is_refused_by_name_with_the_check_to_run(self):
        package = self.package([100_000, 196_607, 100_000])
        for contents in (True, False):
            with self.subTest(contents=contents), self.assertRaisesRegex(
                    EngineError, r"part0002 has a Kaiju index of BWT length 196,607 .*scripts/check_last_letter.py"):
                DatabaseCatalog.pin(package, self.engine, contents=contents)
        # only the diagnosis may open it
        pin = DatabaseCatalog.pin(package, self.engine, contents=False, allow_kaiju_end_of_bwt=True)
        self.assertEqual(len(pin.parts), 3)

    def engine_of(self, build_id, version, index_format):
        """Another engine package beside the test one: its Kaiju version and index format label."""
        folder = self.root / "engines" / build_id
        folder.mkdir(parents=True)
        (folder / "kaiju").write_bytes(b"fixture binary")
        data = json.loads((self.root / "engines" / "test" / "engine.json").read_text(encoding="utf-8"))
        data.update(build_id=build_id, upstream_version=version, index_format=index_format,
                    executables={"kaiju": {"path": "kaiju", "sha256": sha256_file(folder / "kaiju")}})
        (folder / "engine.json").write_text(json.dumps(data), encoding="utf-8")
        return EngineRegistry(folder.parent).pin(build_id)

    def test_a_kaiju_1_10_3_database_whose_index_cannot_be_read_is_refused(self):
        # another format label, in the database and its engine, skipped the header check,
        # so one part in the window (L 131,000) reached a monolithic job
        package = self.package([131_000], index_format="alternate")
        same = self.engine_of("alternate", "1.10.3", "alternate")
        for contents in (True, False):
            with self.subTest(contents=contents), self.assertRaisesRegex(
                    EngineError, r"'alternate' is not the audited Kaiju 1\.10\.3 index .*kaiju_last_letter_bug"):
                DatabaseCatalog.pin(package, same, contents=contents)
        self.assertEqual(len(DatabaseCatalog.pin(package, same, allow_kaiju_end_of_bwt=True).parts), 1)
        # the window is Kaiju 1.10.3's: another Kaiju's index is not asked for its lengths
        newer = self.engine_of("newer", "1.10.4", "alternate")
        self.assertEqual(len(DatabaseCatalog.pin(package, newer).parts), 1)

    def test_parts_outside_the_window_are_admitted_even_when_the_whole_is_in_it(self):
        # 65,536 + 65,408: each part is in the first 2^16 block or just past it; the whole (131,000) is in the window
        package = self.package([65_536, 65_464])
        self.assertEqual(len(DatabaseCatalog.pin(package, self.engine).parts), 2)


class RestoreRoutingTests(unittest.TestCase):
    """build_nr_euk.restore_fasta: mppack restore replays v1, so a v2 pack is restored by the Python."""
    def setUp(self):
        spec = importlib.util.spec_from_file_location("build_nr_euk_n128", ROOT / "scripts" / "build_nr_euk.py")
        self.script = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {"fcntl": mock.Mock()}):  # a Linux script; restore_fasta needs no lock
            spec.loader.exec_module(self.script)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        nodes = self.root / "nodes.dmp"
        nodes.write_text("1\t|\t1\t|\n10\t|\t1\t|\n20\t|\t1\t|\n", encoding="utf-8")
        self.fasta = self.root / "work" / "proteins.faa"
        self.fasta.parent.mkdir()
        self.data = b"".join(protein(name, 10, length, n) for n, (name, length) in enumerate(SHIFTED))
        self.fasta.write_bytes(self.data)
        self.staging = self.root / "staging"
        self.staging.mkdir()
        self.split = split_prepared(self.fasta, nodes, self.staging / "split", 2, pack=self.staging / "proteins",
                                    part_files=False)
        self.lean = {"split": {"source": {"path": str(self.fasta), "sha256": sha256_file(self.fasta),
                                          "size_bytes": len(self.data)},
                               "parts": self.split["parts"], "partition_rule": self.split["partition_rule"]}}
        self.fasta.unlink()
        self.prepared = mock.Mock(path=self.fasta)

    def test_a_v2_pack_never_goes_to_mppack_restore(self):
        self.assertEqual(self.split["partition_rule"], PARTITION_V2)
        with mock.patch.object(self.script.native_pack, "restore", side_effect=AssertionError("mppack restore")), \
                mock.patch.object(self.script, "log"), mock.patch.object(self.script, "durable_dir"):  # Linux fsync
            self.script.restore_fasta(self.prepared, self.staging, self.lean, self.root, False, pack_tool=Path("mppack"))
        self.assertEqual(self.fasta.read_bytes(), self.data)

    def test_a_build_of_another_folder_never_writes_over_this_one_s_proteins(self):
        """Two work folders, one destination: the staged build's proteins are not these records."""
        self.lean["split"]["source"]["path"] = str(self.root / "other" / "proteins.faa")
        with mock.patch.object(self.script, "log"), self.assertRaises(SystemExit) as raised:
            self.script.restore_fasta(self.prepared, self.staging, self.lean, self.root, False)
        self.assertIn("holds a build of", str(raised.exception))
        self.assertFalse(self.fasta.exists())      # nothing was written in its place

    def test_a_v1_pack_still_goes_to_mppack_restore(self):
        self.lean["split"]["partition_rule"] = PARTITION_V1

        def restore(tool, folder, ids, target, check=None):
            return restore_prepared_fasta(folder, ids, target)
        with mock.patch.object(self.script.native_pack, "restore", side_effect=restore) as native, \
                mock.patch.object(self.script, "log"), mock.patch.object(self.script, "durable_dir"):  # Linux fsync
            self.script.restore_fasta(self.prepared, self.staging, self.lean, self.root, False, pack_tool=Path("mppack"))
        self.assertEqual(native.call_count, 1)
        self.assertEqual(self.fasta.read_bytes(), self.data)


if __name__ == "__main__":
    unittest.main()
