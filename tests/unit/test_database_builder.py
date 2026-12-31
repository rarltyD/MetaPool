"""Publication/provenance checks; the fake builder supplies only an FMI header.

These tests exercise package integrity, not Kaiju search or equivalence.
"""
import copy
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)
from metapool.core.files import publish_directory
from metapool.database.catalog import DatabaseCatalog
from metapool.database.format import OWN_LETTERS
from metapool.database.manager import (build_database, import_database, packed_records, prepared_records,
                                       database_id, split_prepared, verify_protein_pack, _BuildRunner)
from metapool.engines.kaiju.registry import EngineError, EngineRegistry, sha256_file
from metapool.platform.process import ProcessCancelled, ProcessRunner
from metapool.results.mem_replay import MemReplayError, ReplayLimits
from metapool.results.packed_reference import database_packed_reference
from test_install_update import MOVER, ROOT  # the mover that sees no database build of this computer


class DatabaseBuilderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.nodes = self.root / "nodes.dmp"
        self.nodes.write_text("1\t|\t1\t|\n10\t|\t1\t|\n20\t|\t1\t|\n", encoding="utf-8")
        self.names = self.root / "names.dmp"
        self.names.write_text("1\t|\troot\t|\t\t|\tscientific name\t|\n", encoding="utf-8")
        self.proteins = self.root / "reference.faa"
        self.proteins.write_bytes(b">duplicate_10\nACDE\n>other_20\nACDEF\n>duplicate_10\nACDE\n")
        self.target = self.root / "databases" / "built-v1"
        folder = self.root / "engines" / "test"
        folder.mkdir(parents=True)
        (folder / "kaiju").write_bytes(b"fixture binary")
        data = {"schema_version": 1, "engine_name": "kaiju", "build_id": "test", "upstream_version": "1.10.3",
                "upstream_commit": "a" * 40, "build_kind": "upstream", "patchset": None,
                "platform": "linux", "adapter_protocol": "kaiju-dna-v1", "index_format": "kaiju-native-LP64-le-v1.10.3",
                "executables": {"kaiju": {"path": "kaiju", "sha256": sha256_file(folder / "kaiju")}}}
        (folder / "engine.json").write_text(json.dumps(data), encoding="utf-8")
        self.engine = EngineRegistry(folder.parent).pin("test")
        self.index_callback = lambda _: None
        owner = self
        class HeaderOnlyBuilder:
            def __init__(self, *_):
                pass
            def build_index(self, *, proteins, prefix, **_):
                records = list(prepared_records(proteins))
                residues = sum(row[3] for row in records)
                index = prefix.with_suffix(".fmi")
                index.parent.mkdir(parents=True, exist_ok=True)
                index.write_bytes(struct.pack("<qii", residues + len(records), len(records), 22) + OWN_LETTERS)
                owner.index_callback(index)
                return index
        self.builder = HeaderOnlyBuilder

    def test_a_wrong_name_of_the_database_is_told_before_the_work_begins(self):
        """The builder of nr_euk downloaded hundreds of GB first, and its --work folder kept the wrong name."""
        import argparse
        cli = argparse.ArgumentParser()
        cli.add_argument("--db-id", type=database_id)
        for right in ("nr_euk-2026.12", "a" * 128):
            self.assertEqual(cli.parse_args(["--db-id", right]).db_id, right)
        for wrong in ("nr euk", "../x", "база", "", "-x", "a/b", "a" * 129):     # the window would not show the last one
            with self.subTest(wrong=wrong), self.assertRaisesRegex(argparse.ArgumentTypeError, "no database ID: Latin letters"):
                database_id(wrong)
        for script in ("build_nr_euk", "build_viruses", "nr_euk_from_fmi"):
            text = (Path(__file__).resolve().parents[2] / "scripts" / f"{script}.py").read_text(encoding="utf-8")
            self.assertIn('"--db-id", type=database_id', text, script)

    def build(self, **kwargs):
        with patch("metapool.database.lean_build.KaijuAdapter", self.builder):
            return build_database(self.engine, self.proteins, self.nodes, self.target,
                                  "built-v1", 2, names=self.names, **kwargs)

    def receipts(self):
        return {role: {"schema_version": 1, "import_id": "receipt-1", "file": path.name,
                       "native_path": str(path.resolve()), "path": str(path.resolve()),
                       "source_path": "/mapped/input/" + path.name, "origin": "C:\\input\\" + path.name,
                       "sha256": sha256_file(path), "size_bytes": path.stat().st_size}
                for role, path in (("prepared_fasta", self.proteins), ("nodes", self.nodes), ("names", self.names))}

    def assert_failed(self):
        # nothing is published; the staging stays with
        # its failure note and no database.json, and the same call continues it.
        self.assertFalse(self.target.exists())
        staging = self.target.parent / ".built-v1.lean-building"
        self.assertFalse((staging / "database.json").exists())
        failure = json.loads((staging / "build_failure.json").read_text(encoding="utf-8"))
        self.assertIs(failure["ready"], False)

    def staging(self):
        return self.target.parent / ".built-v1.lean-building"

    def assert_refused_before_build(self):
        self.assertFalse(self.target.exists())
        self.assertFalse(self.staging().exists())

    def test_frozen_receipts_context_and_duplicate_multiplicity_in_ready_package(self):
        receipts, context = self.receipts(), {"backend": "wsl", "runtime": {"id": "pinned-v2", "uid": 0}}
        expected_receipts, expected_context = copy.deepcopy(receipts), copy.deepcopy(context)
        def mutate_caller(_):
            receipts["nodes"]["sha256"] = "0" * 64
            context["runtime"]["id"] = "later-runtime"
        package = self.build(source_provenance=receipts, execution_context=context, on_progress=mutate_caller)
        data = json.loads((package / "database.json").read_text(encoding="utf-8"))
        self.assertEqual(data["provenance"]["input_receipts"], expected_receipts)
        self.assertEqual(data["execution_context"], expected_context)
        self.assertEqual(data["builder"], {"build_id": "test", "upstream_commit": "a" * 40,
                                         "manifest_sha256": self.engine.manifest_hash})
        pin = DatabaseCatalog.pin(package, self.engine)
        pin.verify(self.engine)
        self.assertEqual(data["record_count"], 3)
        self.assertEqual(data["protein_residues"], 13)
        self.assertFalse(data["equivalence"]["partitioned_certified"])
        # Packed proteins replace the part FASTA files and the ledger.
        self.assertFalse((package / "prepared").exists())
        self.assertNotIn("record_ledger", data)
        self.assertTrue(all("prepared" not in p and "prepared_sha256" not in p for p in data["parts"]))
        self.assertEqual(pin.protein_pack, package / "proteins" / "manifest.json")
        reference = database_packed_reference(pin.protein_pack, data["protein_pack"]["sha256"],
                                              tuple(p["id"] for p in data["parts"]))
        records = sorted((reference.record(part, local), reference.text(part, local, 0))
                         for part in reference.parts for local in range(reference.part_counts(part)[0]))
        self.assertEqual(records, [((1, "duplicate_10", 4, 10), b"ACDE"), ((2, "other_20", 5, 20), b"ACDEF"),
                                   ((3, "duplicate_10", 4, 10), b"ACDE")])
        self.assertEqual(reference.lineage(20), [20, 1])
        self.assertEqual({p: reference.part_counts(p) for p in reference.parts},
                         {p["id"]: (p["record_count"], p["protein_residues"]) for p in data["parts"]})

    def test_proteins_not_in_kaijus_prepared_form_are_refused_clearly(self):
        # one build, which needs Kaiju's prepared form (kaiju-convertNR, kaiju-makedb).
        for content, shown in ((b">duplicate_10\nACDE\n>other_20\nACDXF\n", "other_20"),
                               (b">duplicate_10 description\nACDE\n", "duplicate_10 description"),
                               (b">duplicate_10\nAC\nDE\n", "DE"),  # a second sequence line
                               (b">duplicate_10\nacde\n", "duplicate_10")):
            with self.subTest(content=content):
                self.proteins.write_bytes(content)
                with self.assertRaisesRegex(EngineError, r"\(>?" + shown + r"\) is not in Kaiju's prepared form.*"
                                            r"kaiju-convertNR"):
                    self.build()
                self.assertFalse(self.target.exists())
                # nothing of a refused input stays beside the databases
                self.assertFalse((self.target.parent / ".built-v1.lean-building").exists())

    def test_a_failed_import_leaves_no_copy(self):
        # an artifact that changed during the copy stops the import; the hidden
        # staging copy is removed (it can be hundreds of GB) and nothing is published.
        package = self.build()
        catalog = self.root / "installed"
        real = shutil.copyfile
        calls = []

        def copy_then_change(source, target, *args, **kwargs):
            result = real(source, target, *args, **kwargs)
            calls.append(target)
            if len(calls) == 2:
                with open(target, "ab") as stream:
                    stream.write(b"x")
            return result
        with patch("metapool.database.manager.shutil.copyfile", copy_then_change):
            with self.assertRaisesRegex(EngineError, "differs"):
                import_database(package, catalog, self.engine)
        self.assertEqual(sorted(p.name for p in catalog.iterdir()), [])
        import_database(package, catalog, self.engine)  # again, now whole
        self.assertEqual(sorted(p.name for p in catalog.iterdir()), [package.name])

    def test_packed_proteins_are_pinned_and_copied_on_import(self):
        package = self.build()
        installed = import_database(package, self.root / "installed", self.engine)
        pin = DatabaseCatalog.pin(installed, self.engine)
        data = json.loads((installed / "database.json").read_text(encoding="utf-8"))
        reference = database_packed_reference(pin.protein_pack, data["protein_pack"]["sha256"],
                                              tuple(p["id"] for p in data["parts"]))
        self.assertEqual(reference.records, 3)
        self.assertFalse((installed / "proteins" / "part0001.seq").exists())  # 13-bit only
        with (installed / "proteins" / "part0001.r13").open("r+b") as stream:
            first = stream.read(1)
            stream.seek(0)
            stream.write(bytes([first[0] ^ 1]))  # one changed bit: another letter
        with self.assertRaisesRegex(MemReplayError, "changed"):
            database_packed_reference(pin.protein_pack, data["protein_pack"]["sha256"],
                                      tuple(p["id"] for p in data["parts"]))
        (installed / "proteins" / "manifest.json").write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(EngineError, "replay source|changed"):
            DatabaseCatalog.pin(installed, self.engine)

    def test_packed_build_writes_no_ledger_and_verifies_against_its_source(self):
        split = split_prepared(self.proteins, self.nodes, self.root / "split", 2, pack=self.root / "pack")
        self.assertIsNotNone(split["pack"])
        self.assertIsNone(split["ledger_sha256"])
        self.assertFalse((self.root / "split" / "records.jsonl").exists())
        package = self.build()
        self.assertEqual(verify_protein_pack(package, self.proteins), {"records": 3, "residues": 13})
        self.assertEqual([row[:4] for row in packed_records(package)],
                         [(1, "part0001", "duplicate_10", 10), (2, "part0002", "other_20", 20),
                          (3, "part0001", "duplicate_10", 10)])
        other = self.root / "other.faa"
        other.write_bytes(b">duplicate_10\nACDE\n>other_20\nACDEG\n>duplicate_10\nACDE\n")
        with self.assertRaisesRegex(ValueError, "record 2 differs"):
            verify_protein_pack(package, other)

    def test_abandoned_pack_writes_the_same_ledger_as_a_build_without_pack(self):
        cases = {"first": b">a_10\nXCDE\n>b_20\nACDEF\n>c_10\nAC\n>d_20\nWY\n",
                 "middle": b">a_10\nACDE\n>b_20\nACDEF\n>c_10\nAzC\n>d_20\nWY\n",
                 "last": b">a_10\nACDE\n>b_20\nACDEF\n>c_10\nAC\n>d_20\nWYB\n"}
        for label, raw in cases.items():
            with self.subTest(label=label):
                source = self.root / f"{label}.faa"
                source.write_bytes(raw)
                plain = split_prepared(source, self.nodes, self.root / f"{label}-plain", 2)
                abandoned = split_prepared(source, self.nodes, self.root / f"{label}-pack", 2,
                                           pack=self.root / f"{label}-proteins")
                self.assertIsNone(abandoned["pack"])
                self.assertFalse((self.root / f"{label}-proteins").exists())
                self.assertEqual((self.root / f"{label}-pack" / "records.jsonl").read_bytes(),
                                 (self.root / f"{label}-plain" / "records.jsonl").read_bytes())
                self.assertEqual(abandoned["ledger_sha256"], plain["ledger_sha256"])
                self.assertEqual(abandoned["parts"], plain["parts"])

    def test_taxonomy_unreadable_for_the_pack_writes_the_whole_ledger(self):
        # A lineage deeper than the replay bound: the builder accepts it, the pack does not.
        nodes = self.root / "nodes-deep.dmp"
        nodes.write_text("1\t|\t1\t|\n" + "".join(f"{n}\t|\t{n - 1 if n > 2 else 1}\t|\n" for n in range(2, 5001)),
                         encoding="utf-8")
        self.proteins.write_bytes(b">a_5000\nACDE\n>b_20\nACDEF\n>c_5000\nAC\n")
        plain = split_prepared(self.proteins, nodes, self.root / "plain", 2)
        abandoned = split_prepared(self.proteins, nodes, self.root / "abandoned", 2, pack=self.root / "proteins")
        self.assertIsNone(abandoned["pack"])
        self.assertFalse((self.root / "proteins").exists())
        self.assertEqual((self.root / "abandoned" / "records.jsonl").read_bytes(),
                         (self.root / "plain" / "records.jsonl").read_bytes())

    def test_build_without_protein_pack_is_refused(self):
        with self.assertRaisesRegex(ValueError, "packed proteins"):
            self.build(protein_pack=False)
        self.assertFalse(self.target.exists())

    def test_pinning_drops_the_pages_of_database_files_only(self):
        # the first hash of a database leaves nothing in the page cache;
        # the manifest and taxonomy keep their pages.
        from metapool.engines.kaiju import registry
        package = self.build()
        data = json.loads((package / "database.json").read_text(encoding="utf-8"))
        pack = json.loads((package / "proteins" / "manifest.json").read_text(encoding="utf-8"))
        advised = []
        registry._HASHED.clear()
        with patch.object(registry.os, "POSIX_FADV_DONTNEED", 4, create=True), \
                patch.object(registry.os, "posix_fadvise",
                             lambda fd, offset, length, advice: advised.append(advice), create=True):
            pin = DatabaseCatalog.pin(package, self.engine)
            self.assertEqual(len(advised), len(pin.parts) + len(pin.replay_sources))
            advised.clear()
            database_packed_reference(pin.protein_pack, data["protein_pack"]["sha256"],
                                      tuple(p["id"] for p in data["parts"]))
        self.assertEqual(len(advised), len(pack["files"]) + len(pack["source_files"]))

    def test_listing_a_catalogue_does_not_read_index_contents(self):
        package = self.build()
        index = next((package / "indices").glob("*.fmi"))
        index.write_bytes(index.read_bytes() + b"changed after the header")
        pin = DatabaseCatalog.pin(package, self.engine, contents=False)
        with self.assertRaisesRegex(EngineError, "modified database part"):
            pin.verify(self.engine)
        index.unlink()
        with self.assertRaises(EngineError):
            DatabaseCatalog.pin(package, self.engine, contents=False)

    def test_update_moves_finished_databases_to_the_new_runtime(self):
        old, new = self.root / "runtime-v1", self.root / "runtime-v2"
        (old / "databases" / "nr").mkdir(parents=True)
        (old / "databases" / "nr" / "database.json").write_text("{}", encoding="utf-8")
        (old / "databases" / ".nr.building-x").mkdir()
        result = subprocess.run([sys.executable, "-B", "-c", MOVER, str(ROOT / "scripts"), "--source", str(old), "--destination", str(new)],
                                capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(result.stdout), {"moved": [{"name": "nr", "from": str(old)}], "left": []})
        self.assertTrue((new / "databases" / "nr" / "database.json").is_file())
        self.assertFalse((old / "databases" / "nr").exists())
        self.assertTrue((old / "databases" / ".nr.building-x").is_dir())

    def test_refusal_names_the_builder_once(self):
        # a builder started as the program itself was
        # named twice ("build_nr_euk.py build_nr_euk.py (pid 2419)")
        import importlib.util
        script = Path(__file__).resolve().parents[2] / "scripts" / "move_databases_linux.py"
        spec = importlib.util.spec_from_file_location("move_databases_linux_test", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        short = module.short_command
        self.assertEqual(short([b"/tmp/x/build_nr_euk.py", b"--out", b"/a"]), "build_nr_euk.py")
        self.assertEqual(short([b"/home/m/bin/kaiju-mkbwt", b"-n", b"16", b"-a", b"ACDEFGHIKLMNPQRSTVWY"]),
                         "kaiju-mkbwt")
        self.assertEqual(short([b"/r/python/lib/ld-linux-x86-64.so.2", b"--library-path", b"/r/python/lib",
                                b"/r/python/bin/python3", b"-B", b"/app/scripts/convert_database.py", b"--from", b"x"]),
                         "ld-linux-x86-64.so.2 convert_database.py")
        self.assertEqual(short([b"less", b"/app/scripts/check_last_letter.py"]), "less check_last_letter.py")

    def test_update_survey_conflicts_and_moving_back(self):
        # the update needs the unfinished jobs, every source and a way back. A name that is
        # taken stays where it is and is said: it must not stop the whole move, and every later try too.
        home = self.root / "home"
        old, partial, new = (home / f"metapool-wsl-runtime-v{n}" for n in (9, 10, 11))
        for runtime, name in ((old, "nr"), (old, "tiny"), (partial, "stranded")):
            (runtime / "databases" / name).mkdir(parents=True)
            (runtime / "databases" / name / "database.json").write_text("{}", encoding="utf-8")
        (old / "worker-manifest.json").write_text("{}", encoding="utf-8")
        for run, state in (("a", "completed"), ("b", "cancelled")):
            (old / "runs" / run).mkdir(parents=True)
            (old / "runs" / run / "state.json").write_text(json.dumps({"state": state}), encoding="utf-8")
        def call(*args):
            return subprocess.run([sys.executable, "-B", "-c", MOVER, str(ROOT / "scripts"), *map(str, args)], capture_output=True, text=True)
        found = json.loads(call("--survey", home).stdout)
        self.assertEqual([(r["number"], r["complete"], r["databases"]) for r in found["runtimes"]],
                         [(9, True, ["nr", "tiny"]), (10, False, ["stranded"])])
        self.assertEqual(found["runtimes"][0]["unfinished_runs"], [{"run_id": "b", "state": "cancelled"}])
        (new / "databases" / "tiny").mkdir(parents=True)
        (new / "databases" / "tiny" / "database.json").write_text('{"own": 1}', encoding="utf-8")
        answer = json.loads(call("--source", old, "--source", partial, "--destination", new).stdout)
        self.assertEqual(sorted(entry["name"] for entry in answer["moved"]), ["nr", "stranded"])
        self.assertEqual(answer["left"], [{"name": "tiny", "from": str(old)}])
        self.assertEqual((new / "databases" / "tiny" / "database.json").read_text(encoding="utf-8"), '{"own": 1}')
        self.assertTrue((old / "databases" / "tiny" / "database.json").is_file())
        (new / "databases" / "tiny" / "database.json").unlink()
        (new / "databases" / "tiny").rmdir()
        moved = json.loads(call("--source", old, "--source", partial, "--destination", new).stdout)["moved"]
        self.assertEqual(sorted(entry["name"] for entry in moved), ["tiny"])
        back = json.loads(call("--source", new, "--destination", old, "--names", "nr", "tiny").stdout)["moved"]
        self.assertEqual(sorted(entry["name"] for entry in back), ["nr", "tiny"])
        self.assertEqual(sorted(p.name for p in (old / "databases").iterdir()), ["nr", "tiny"])
        self.assertEqual([p.name for p in (new / "databases").iterdir()], ["stranded"])

    def test_packed_proteins_respect_the_replay_bounds(self):
        package = self.build()
        data = json.loads((package / "database.json").read_text(encoding="utf-8"))
        with self.assertRaisesRegex(MemReplayError, "bounds"):
            database_packed_reference(package / "proteins" / "manifest.json", data["protein_pack"]["sha256"],
                                      tuple(p["id"] for p in data["parts"]),
                                      limits=ReplayLimits(max_protein_residues=4))
        with self.assertRaisesRegex(MemReplayError, "parts"):
            database_packed_reference(package / "proteins" / "manifest.json", data["protein_pack"]["sha256"],
                                      ("part0002", "part0001"))

    def test_default_metadata_stays_optional(self):
        package = self.build()
        data = json.loads((package / "database.json").read_text(encoding="utf-8"))
        self.assertNotIn("execution_context", data)
        self.assertNotIn("input_receipts", data["provenance"])
        self.assertEqual(set(data["provenance"]["source_pins"]), {"prepared_fasta", "nodes", "names"})

    def test_taxonomy_inputs_remain_pinned_through_index_building(self):
        # the indexes are built from the packed proteins (pinned by the split and
        # checked by SHA-256), so the prepared FASTA is not needed after the split; the
        # taxonomy files still must not change until publication.
        for role in ("nodes", "names"):
            with self.subTest(role=role):
                originals = {self.nodes: self.nodes.read_bytes(), self.names: self.names.read_bytes()}
                path = {"nodes": self.nodes, "names": self.names}[role]
                self.index_callback = lambda _, path=path: path.write_bytes(originals[path] + b"\n")
                with self.assertRaisesRegex(EngineError, role + " input changed"):
                    self.build()
                self.assert_failed()
                for original, raw in originals.items():
                    original.write_bytes(raw)
                shutil.rmtree(self.staging())

    def test_mutation_before_split_cannot_repin_a_different_fasta(self):
        def progress(_):
            self.proteins.write_bytes(b">changed_10\nACDE\n>other_20\nACDE\n")
        with self.assertRaisesRegex(EngineError, "changed before splitting"):
            self.build(source_provenance=self.receipts(), on_progress=progress)
        self.assert_failed()

    def test_source_or_engine_change_during_final_validation_cannot_publish(self):
        original_pin = DatabaseCatalog.pin
        for change in ("names", "engine"):
            with self.subTest(change=change):
                path = self.names if change == "names" else self.engine.root / "kaiju"
                original = path.read_bytes()
                def validate_then_mutate(package, engine):
                    pin = original_pin(package, engine)
                    path.write_bytes(original + b"changed")
                    return pin
                with patch("metapool.database.lean_build.DatabaseCatalog.pin", side_effect=validate_then_mutate):
                    with self.assertRaises(EngineError):
                        self.build()
                self.assert_failed()
                path.write_bytes(original)
                shutil.rmtree(self.staging())

    def test_wrong_receipt_hash_path_size_or_role_rejects_before_build(self):
        def unexpected(_):
            self.fail("Indexer must not run with mismatched source receipts")
        self.index_callback = unexpected
        for field in ("sha256", "native_path", "size_bytes", "role"):
            with self.subTest(field=field):
                receipts = self.receipts()
                if field == "role":
                    receipts.pop("names")
                else:
                    receipts["nodes"][field] = {"sha256": "0" * 64, "native_path": str(self.proteins), "size_bytes": True}[field]
                with self.assertRaises(EngineError):
                    self.build(source_provenance=receipts)
                self.assert_refused_before_build()

    def test_a_refused_staged_package_is_never_published(self):
        # the parts are probed before the database is published and listed in the window
        seen = []
        def refuse(staging, manifest):
            seen.append((staging.name, len(manifest["parts"]),
                         json.loads((staging / "database.json").read_text(encoding="utf-8"))["db_id"]))
            raise RuntimeError("probe refused")
        with self.assertRaisesRegex(EngineError, "probe refused"):
            self.build(before_publication=refuse)
        self.assert_failed()
        self.assertEqual(seen[0][0], ".built-v1.lean-building")
        self.assertEqual(seen[0][1:], (2, "built-v1"))
        accepted = []
        self.build(before_publication=lambda staging, manifest: accepted.append(manifest["db_id"]))
        self.assertEqual(accepted, ["built-v1"])
        self.assertTrue((self.target / "database.json").is_file())

    def test_cancellation_at_publication_boundary_keeps_only_failed_staging(self):
        cancelled = threading.Event()
        def cancel_then_publish(source, destination, **kwargs):
            cancelled.set()
            publish_directory(source, destination, **kwargs)
        with patch("metapool.database.lean_build.publish_directory", side_effect=cancel_then_publish):
            with self.assertRaises(ProcessCancelled):
                self.build(cancel_event=cancelled)
        self.assert_failed()

    def test_publication_race_preserves_existing_empty_version(self):
        def create_target_then_publish(source, destination, **kwargs):
            destination.mkdir()
            publish_directory(source, destination, **kwargs)
        with patch("metapool.database.lean_build.publish_directory", side_effect=create_target_then_publish):
            with self.assertRaisesRegex(EngineError, "already exists"):
                self.build()
        self.assertTrue(self.target.is_dir())
        self.assertEqual(list(self.target.iterdir()), [])
        self.assertFalse((self.staging() / "database.json").exists())

    def test_builder_error_and_progress_error_do_not_leave_ready_package(self):
        for location in ("builder", "progress"):
            with self.subTest(location=location):
                def fail(_):
                    raise RuntimeError("injected failure")
                self.index_callback = fail if location == "builder" else (lambda _: None)
                with self.assertRaisesRegex(EngineError, "injected failure"):
                    self.build(on_progress=fail if location == "progress" else None)
                self.assert_failed()
                shutil.rmtree(self.staging())

    def test_final_notification_failure_does_not_invalidate_published_package(self):
        cancelled = threading.Event()
        def progress(message):
            if message.startswith("Database ready"):
                cancelled.set()
                raise RuntimeError("transport closed after publication")
        package = self.build(cancel_event=cancelled, on_progress=progress)
        self.assertTrue(cancelled.is_set())
        DatabaseCatalog.pin(package, self.engine).verify(self.engine)
        self.assertFalse(self.staging().exists())

    def test_command_log_records_actual_termination_even_on_failure(self):
        log = self.root / "commands.jsonl"
        runner = _BuildRunner(log)
        facts = {"scope": "linux-process-group", "signals_sent": ["SIGTERM", "SIGKILL"], "native_stop_confirmed": True}
        def fail(instance, argv, **kwargs):
            instance.last_termination = facts
            raise ProcessCancelled("stopped")
        with patch.object(ProcessRunner, "run", fail):
            with self.assertRaises(ProcessCancelled):
                runner.run(["kaiju-mkbwt"], cwd=self.root, stdout=self.root / "stdout", stderr=self.root / "stderr")
        entry = json.loads(log.read_text(encoding="utf-8"))
        self.assertEqual(entry["termination"], facts)
        self.assertIn("ProcessCancelled", entry["error"])


class PreparedRecordTests(unittest.TestCase):
    def records(self, text: bytes):
        from metapool.database.manager import prepared_records
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "p.faa"
            path.write_bytes(text)
            return list(prepared_records(path))

    def test_letters_of_any_case_and_blanks_are_counted_as_before(self):
        rows = self.records(b">a_1\nACD efg\t\r\nX\n>b_2 description\nmmm\n")
        self.assertEqual([(header, taxid, residues) for _, header, taxid, residues in rows],
                         [("a_1", 1, 7), ("b_2", 2, 3)])
        self.assertEqual(rows[0][0], b">a_1\nACD efg\t\r\nX\n")

    def test_digits_symbols_and_non_ascii_letters_are_rejected(self):
        for line in (b"AC1D\n", b"AC*D\n", "ACÉD\n".encode("utf-8"), b"AC\x00D\n"):
            with self.assertRaisesRegex(ValueError, "unsupported characters"):
                self.records(b">a_1\n" + line)


if __name__ == "__main__":
    unittest.main()
