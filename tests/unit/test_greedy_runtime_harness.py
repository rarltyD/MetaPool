"""Sanity checks on differential inputs and evidence readers, not Kaiju proof."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from metapool.database.manager import prepared_records
from metapool.runtime.input import canonicalize, read_records


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests" / "fixtures" / "greedy-runtime" / "data"
HARNESS_PATH = ROOT / "tests" / "runtime" / "run_linux_greedy_jobs.py"
if not HARNESS_PATH.exists():  # the copy published on GitHub has tests/unit only
    raise unittest.SkipTest("tests/runtime/run_linux_greedy_jobs.py is not in this copy")
SPEC = importlib.util.spec_from_file_location("greedy_runtime_harness", HARNESS_PATH)
HARNESS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(HARNESS)


class GreedyRuntimeInputs(unittest.TestCase):
    def test_duplicate_prepared_headers_are_distinct_original_records(self):
        manifest = json.loads((FIXTURE / "manifest.json").read_text(encoding="utf-8"))
        records = list(prepared_records(FIXTURE / "mono.faa"))
        duplicate = [row for row in records if row[1] == "DUPLICATE_110"]
        self.assertEqual(len(records), manifest["record_count"])
        self.assertEqual(len(duplicate), 3)
        self.assertEqual(duplicate[0], duplicate[2])
        self.assertNotEqual(duplicate[0], duplicate[1])
        self.assertEqual(sum(row[3] for row in records), manifest["protein_residues"])
        for name, pin in manifest["files"].items():
            self.assertEqual(HARNESS.sha256_file(FIXTURE / name), pin["sha256"])

    def test_repeated_source_names_keep_three_ordinal_objects(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            count = canonicalize(FIXTURE / "extra_reads.fna", destination=folder / "reads.fna",
                                 metadata=folder / "reads.jsonl")
            metadata = [json.loads(line) for line in (folder / "reads.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(count, 15)
            self.assertEqual(len({row["id"] for row in metadata}), count)
            self.assertTrue(all(row["header1"].startswith("duplicate source/1") for row in metadata[:3]))
            self.assertEqual([row["ordinal"] for row in metadata[:3]], [1, 2, 3])

    def test_paired_evalue_input_exercises_separate_floating_point_divisions(self):
        first = next(read_records(FIXTURE / "boundary_pairs_1.fna"))
        second = next(read_records(FIXTURE / "boundary_pairs_2.fna"))
        separate = len(first.sequence) / 3.0 + len(second.sequence) / 3.0
        combined = (len(first.sequence) + len(second.sequence)) / 3.0
        self.assertNotEqual(separate, combined)
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            canonicalize(FIXTURE / "boundary_pairs_1.fna", reads2=FIXTURE / "boundary_pairs_2.fna",
                         destination=folder / "first.fna", destination2=folder / "second.fna",
                         metadata=folder / "reads.jsonl")
            metadata = json.loads((folder / "reads.jsonl").read_text(encoding="utf-8"))
            self.assertEqual(metadata["query_length"], separate)

    def test_alternate_assignment_retains_duplicate_raw_bytes_and_ordinals(self):
        with tempfile.TemporaryDirectory() as folder:
            package = Path(folder) / "package"
            description = HARNESS.alternate_split(FIXTURE / "mono.faa", FIXTURE / "nodes.dmp", package, 3)
            for part in description["parts"]:
                # This unit case verifies the source ledger only. It does not
                # build an FMI or pretend that prepared bytes are an index.
                part["sha256"] = part["prepared_sha256"]
            manifest = {"db_id": "source-only-unit", "parts": description["parts"],
                        "record_ledger": {"path": "records.jsonl"}}
            (package / "database.json").write_text(json.dumps(manifest), encoding="utf-8")
            result = HARNESS.ordinal_records(package, FIXTURE / "mono.faa")
            self.assertEqual(result["records"], 139)
            self.assertTrue(result["raw_bytes_and_original_ordinals_verified"])
            ledger = package / "records.jsonl"
            records = ledger.read_text(encoding="utf-8").splitlines()
            changed = json.loads(records[66])
            changed["ordinal"] = 66
            records[66] = json.dumps(changed)
            ledger.write_text("\n".join(records) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "ordinal changed"):
                HARNESS.ordinal_records(package, FIXTURE / "mono.faa")

    def test_native_debug_reader_retains_score_for_evalue_rejected_object(self):
        expected = {"mp000000000001": {"status": "U", "taxid": 0, "score": None},
                    "mp000000000002": {"status": "C", "taxid": 110, "score": 90},
                    "mp000000000003": {"status": "U", "taxid": 0, "score": None}}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "debug.log"
            path.write_text("Match ABC (length=11 score=65 num_mm=0)\n"
                            "E-value = 0.012\nU\tmp000000000001\t0\n"
                            "Match DEF (length=12 score=90 num_mm=1)\n"
                            "C\tmp000000000002\t110\t90\n", encoding="utf-8")
            scores = HARNESS.native_latent_scores(path, expected, 65)
            self.assertEqual(scores, {"mp000000000001": 65, "mp000000000002": 90, "mp000000000003": 0})
            with path.open("a", encoding="utf-8") as stream:
                stream.write("U\tmp000000000001\t0\n")
            with self.assertRaisesRegex(ValueError, "duplicate native debug"):
                HARNESS.native_latent_scores(path, expected, 65)


if __name__ == "__main__":
    unittest.main()
