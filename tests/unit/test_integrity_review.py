"""Regression cases found during the independent package/report review."""

import json
import os
from pathlib import Path
import struct
import tempfile
import threading
import unittest
from unittest.mock import patch

from metapool.database.catalog import DatabaseCatalog
from metapool.database.format import OWN_LETTERS
from metapool.database.manager import build_database, import_database, prepared_records
from metapool.engines.kaiju.install import import_engine
from metapool.engines.kaiju.registry import EngineError, EngineRegistry, sha256_file
from metapool.platform.process import ProcessCancelled
from metapool.results.report import ReportError, build_report


class IntegrityReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.engine_root = self.root / "engine-source" / "review"
        self.engine_root.mkdir(parents=True)
        (self.engine_root / "kaiju").write_bytes(b"engine identity")
        engine_data = {"schema_version": 1, "engine_name": "kaiju", "build_id": "review",
                       "upstream_version": "1.10.3", "upstream_commit": "a" * 40,
                       "build_kind": "upstream", "patchset": None,
                       "platform": "windows-native" if os.name == "nt" else "linux",
                       "adapter_protocol": "kaiju-dna-v1", "index_format": "kaiju-native-LP64-le-v1.10.3",
                       "executables": {"kaiju": {"path": "kaiju", "sha256": sha256_file(self.engine_root / "kaiju")}}}
        (self.engine_root / "engine.json").write_text(json.dumps(engine_data), encoding="utf-8")
        self.engine = EngineRegistry(self.engine_root.parent).pin("review")
        self.nodes = self.root / "nodes.dmp"
        self.nodes.write_text("1\t|\t1\t|\n10\t|\t1\t|\n20\t|\t1\t|\n", encoding="utf-8")
        self.reference = self.root / "proteins.faa"
        self.reference.write_bytes(b">one_10\nACDE\n>duplicate_20\nFGHI\n>duplicate_20\nFGHI\n")

        class FakeBuilder:
            def __init__(self, engine, runner=None):
                pass

            def build_index(self, *, proteins, prefix, **kwargs):
                records = list(prepared_records(proteins))
                index = Path(str(prefix) + ".fmi")
                index.parent.mkdir(parents=True, exist_ok=True)
                index.write_bytes(struct.pack("<qii", sum(row[3] for row in records) + len(records),
                                              len(records), 22) + OWN_LETTERS)
                return index

        self.builder = FakeBuilder

    def tearDown(self):
        self.temp.cleanup()

    def package(self):
        package = self.root / "package"
        package.mkdir()
        (package / "nodes.dmp").write_bytes(self.nodes.read_bytes())
        (package / "part.fmi").write_bytes(struct.pack("<qii", 18, 2, 22) + OWN_LETTERS)
        data = {"schema_version": 1, "db_id": "review-db", "ready": True,
                "index_format": self.engine.index_format,
                "taxonomy": {"path": "nodes.dmp", "sha256": sha256_file(package / "nodes.dmp")},
                "record_count": 2, "protein_residues": 16,
                "parts": [{"id": "one", "index": "part.fmi",
                           "sha256": sha256_file(package / "part.fmi"),
                           "record_count": 2, "protein_residues": 16}]}
        (package / "database.json").write_text(json.dumps(data), encoding="utf-8")
        return package, data

    def test_prepared_sources_and_ordinal_ledger_are_pinned(self):
        package, data = self.package()
        (package / "one.faa").write_bytes(b">one_10\nACDE\n")
        (package / "records.jsonl").write_text('{"ordinal":1}\n', encoding="utf-8")
        data["parts"][0].update(prepared="one.faa", prepared_sha256=sha256_file(package / "one.faa"))
        data["record_ledger"] = {"path": "records.jsonl", "sha256": sha256_file(package / "records.jsonl")}
        (package / "database.json").write_text(json.dumps(data), encoding="utf-8")
        pin = DatabaseCatalog.pin(package, self.engine)
        self.assertEqual(len(pin.replay_sources), 2)
        (package / "records.jsonl").write_text('{"ordinal":2}\n', encoding="utf-8")
        with self.assertRaisesRegex(EngineError, "ordinal ledger changed"):
            pin.verify(self.engine)
        with self.assertRaisesRegex(EngineError, "ordinal ledger changed"):
            DatabaseCatalog.pin(package, self.engine)

    def test_partial_or_escaping_replay_sources_are_rejected(self):
        package, data = self.package()
        data["parts"][0].update(prepared="one.faa", prepared_sha256="a" * 64)
        (package / "database.json").write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(EngineError, "all prepared parts"):
            DatabaseCatalog.pin(package, self.engine)
        data["record_ledger"] = {"path": "../records.jsonl", "sha256": "a" * 64}
        (package / "database.json").write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(EngineError, "escapes"):
            DatabaseCatalog.pin(package, self.engine)

    @staticmethod
    def assert_no_ready_staging(test, root):
        for marker in root.glob(".*/database.json"):
            test.assertIsNot(json.loads(marker.read_text(encoding="utf-8")).get("ready"), True,
                             f"A failed staging package remains ready: {marker}")

    def test_full_residue_context_cannot_disagree_with_actual_fmi_header(self):
        package, data = self.package()
        data["protein_residues"] = data["parts"][0]["protein_residues"] = 16000
        (package / "database.json").write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(EngineError):
            DatabaseCatalog.pin(package, self.engine)

    def test_failed_database_import_never_leaves_a_ready_staging_manifest(self):
        package, data = self.package()
        (package / "prepared.faa").write_bytes(b">protein_10\nACDE\n")
        data["parts"][0].update(prepared="prepared.faa", prepared_sha256="0" * 64)
        (package / "database.json").write_text(json.dumps(data), encoding="utf-8")
        catalog = self.root / "installed"
        with self.assertRaises(EngineError):
            import_database(package, catalog, self.engine)
        self.assertFalse((catalog / data["db_id"]).exists())
        self.assert_no_ready_staging(self, catalog)

    def test_failed_final_build_validation_never_leaves_ready_manifest(self):
        catalog = self.root / "databases"
        with patch("metapool.database.lean_build.KaijuAdapter", self.builder), \
                patch("metapool.database.lean_build.DatabaseCatalog.pin",
                      side_effect=EngineError("final validation failed")):
            with self.assertRaisesRegex(EngineError, "final validation failed"):
                build_database(self.engine, self.reference, self.nodes,
                               catalog / "review-db", "review-db", 2)
        self.assertFalse((catalog / "review-db").exists())
        self.assert_no_ready_staging(self, catalog)

    def test_cancel_during_final_build_validation_prevents_publication(self):
        catalog = self.root / "databases"
        cancelled = threading.Event()
        original_pin = DatabaseCatalog.pin

        def pin_and_cancel(package, engine):
            result = original_pin(package, engine)
            cancelled.set()
            return result

        with patch("metapool.database.lean_build.KaijuAdapter", self.builder), \
                patch("metapool.database.lean_build.DatabaseCatalog.pin", side_effect=pin_and_cancel):
            with self.assertRaises(ProcessCancelled):
                build_database(self.engine, self.reference, self.nodes,
                               catalog / "review-db", "review-db", 2, cancel_event=cancelled)
        self.assertFalse((catalog / "review-db").exists())
        self.assert_no_ready_staging(self, catalog)

    def report_inputs(self):
        metadata = self.root / "reads.jsonl"
        metadata.write_text("".join(json.dumps({"id": f"mp{ordinal}", "ordinal": ordinal,
                                               "header1": "original", "header2": None}) + "\n"
                                    for ordinal in range(1, 5)), encoding="utf-8")
        result = self.root / "classification.tsv"
        result.write_text("".join(f"C\tmp{ordinal}\t10\t20\n" for ordinal in range(1, 5)), encoding="utf-8")
        return metadata, result

    def test_metadata_mutation_during_report_cannot_publish_false_provenance(self):
        metadata, result = self.report_inputs()
        calls = 0

        def mutate():
            nonlocal calls
            calls += 1
            if calls == 2:
                metadata.write_text(metadata.read_text().replace("original", "changed"), encoding="utf-8")

        with self.assertRaises(ReportError):
            build_report(result, metadata, self.root / "report", profile_mode="mem", paired=False,
                         check_cancelled=mutate)
        self.assertFalse((self.root / "report").exists())

    def test_result_mutation_during_report_cannot_publish_false_provenance(self):
        metadata, result = self.report_inputs()
        calls = 0

        def mutate():
            nonlocal calls
            calls += 1
            if calls == 6:
                result.write_text(result.read_text().replace("\t20\n", "\t21\n"), encoding="utf-8")

        with self.assertRaises(ReportError):
            build_report(result, metadata, self.root / "report", profile_mode="mem", paired=False,
                         check_cancelled=mutate)
        self.assertFalse((self.root / "report").exists())

    def test_taxonomy_names_mutation_during_report_prevents_publication(self):
        metadata, result = self.report_inputs()
        names = self.root / "names.dmp"
        names.write_text("10\t|\tOriginal species\t|\t\t|\tscientific name\t|\n", encoding="utf-8")
        calls = 0

        def mutate():
            nonlocal calls
            calls += 1
            if calls == 9:
                names.write_text(names.read_text().replace("Original species", "Changed species"), encoding="utf-8")

        with self.assertRaises(ReportError):
            build_report(result, metadata, self.root / "report", profile_mode="mem", paired=False,
                         names=names, check_cancelled=mutate)
        self.assertFalse((self.root / "report").exists())

    def test_zero_classified_report_has_zero_percentage_and_no_taxa_rows(self):
        metadata, result = self.report_inputs()
        result.write_text("".join(f"U\tmp{ordinal}\t0\n" for ordinal in range(1, 5)), encoding="utf-8")
        report = build_report(result, metadata, self.root / "report", profile_mode="greedy", paired=False)
        summary = json.loads((report / "summary.json").read_text())
        self.assertEqual((summary["objects"], summary["classified"], summary["unclassified"]), (4, 0, 4))
        self.assertEqual(summary["percent_classified_all_objects"], 0.0)
        self.assertEqual(summary["taxa_count"], 0)
        self.assertEqual(len((report / "taxa.tsv").read_text().splitlines()), 1)

    def test_prepared_header_cannot_use_a_taxid_different_from_upstream_parser(self):
        # Kaiju read_id splits only at isblank(space/tab), whereas Python
        # bytes.split also treats vertical tab as whitespace. Accepting this
        # header would record taxid10 while the actual engine indexes taxid20.
        for header in (b">one_10\v_20\n", b">   one_10\n", b">\tone_10\n"):
            with self.subTest(header=header):
                self.reference.write_bytes(header + b"ACDE\n")
                with self.assertRaises(ValueError):
                    list(prepared_records(self.reference))

    def test_optional_engine_license_cannot_escape_selected_package(self):
        secret = self.root / "outside-license"
        secret.write_text("outside the selected engine", encoding="utf-8")
        try:
            (self.engine_root / "LICENSE").symlink_to(secret)
        except OSError:
            self.skipTest("This Windows account cannot create file symlinks")
        catalog = self.root / "installed-engines"
        with self.assertRaises(EngineError):
            import_engine(self.engine_root, catalog, check_cli=False)
        self.assertFalse((catalog / "review").exists())


if __name__ == "__main__":
    unittest.main()
