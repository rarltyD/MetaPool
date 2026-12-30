import collections
import hashlib
import json
from pathlib import Path
import struct
import tempfile
import unittest

from metapool.database.format import OWN_LETTERS, fmi_header
from metapool.database.manager import split_prepared, prepared_records, import_database
from metapool.database.catalog import DatabaseCatalog
from metapool.engines.kaiju.registry import EngineError, EngineRegistry, sha256_file


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.nodes = self.root / "nodes.dmp"
        self.nodes.write_text("1\t|\t1\t|\n10\t|\t1\t|\n20\t|\t1\t|\n", encoding="utf-8")
        self.input = self.root / "reference.faa"
        self.input.write_bytes(b">duplicate_10 description\nACDEFG\n>other_20\nacde\n>duplicate_10 description\nACDEFG\n>last_20\nX\n")

    def tearDown(self):
        self.temp.cleanup()

    def engine(self):
        folder = self.root / "engines" / "test"
        folder.mkdir(parents=True)
        (folder / "kaiju").write_bytes(b"fixture binary")
        manifest = {"schema_version": 1, "engine_name": "kaiju", "build_id": "test", "upstream_version": "1.10.3",
                    "upstream_commit": "a" * 40, "build_kind": "upstream", "patchset": None,
                    "platform": "linux", "adapter_protocol": "kaiju-dna-v1", "index_format": "kaiju-native-LP64-le-v1.10.3",
                    "executables": {"kaiju": {"path": "kaiju", "sha256": sha256_file(folder / "kaiju")}}}
        (folder / "engine.json").write_text(json.dumps(manifest), encoding="utf-8")
        return EngineRegistry(folder.parent).pin("test")

    def test_whole_records_multiplicity_and_global_ordinal_survive_split(self):
        first = split_prepared(self.input, self.nodes, self.root / "split1", 3)
        second = split_prepared(self.input, self.nodes, self.root / "split2", 3)
        original = collections.Counter(raw for raw, *_ in prepared_records(self.input))
        actual = collections.Counter(raw for part in first["parts"] for raw, *_ in prepared_records(self.root / "split1" / part["prepared"]))
        self.assertEqual(actual, original)
        self.assertEqual(first, second)
        ledger = [json.loads(line) for line in (self.root / "split1" / "records.jsonl").read_text().splitlines()]
        self.assertEqual([row["ordinal"] for row in ledger], [1, 2, 3, 4])
        self.assertEqual([row["record_sha256"] for row in ledger], [hashlib.sha256(raw).hexdigest() for raw, *_ in prepared_records(self.input)])
        self.assertEqual(first["record_count"], 4)
        self.assertEqual(first["protein_residues"], 17)
        self.assertEqual(self.input.read_bytes(), b">duplicate_10 description\nACDEFG\n>other_20\nacde\n>duplicate_10 description\nACDEFG\n>last_20\nX\n")

    def test_unknown_taxid_empty_part_and_truncating_id_rejected(self):
        self.input.write_bytes(b">record_99\nACDE\n")
        with self.assertRaisesRegex(ValueError, "absent"):
            split_prepared(self.input, self.nodes, self.root / "missing", 1)
        self.input.write_bytes(b">record_10\nACDE\n")
        with self.assertRaisesRegex(ValueError, "at least one"):
            split_prepared(self.input, self.nodes, self.root / "empty", 2)
        self.input.write_bytes(b">" + b"a" * 256 + b"_10\nACDE\n")
        with self.assertRaisesRegex(ValueError, "255"):
            list(prepared_records(self.input))

    def test_native_fmi_header_requires_exact_abi_and_counts(self):
        index = self.root / "part.fmi"
        index.write_bytes(struct.pack("<qii", 18, 2, 22) + OWN_LETTERS)
        self.assertEqual(fmi_header(index, "kaiju-native-LP64-le-v1.10.3"), {"record_count": 2, "protein_residues": 16})
        with self.assertRaisesRegex(EngineError, "audited"):
            fmi_header(index, "unknown-native")
        index.write_bytes(struct.pack("<qii", 2, 2, 22) + OWN_LETTERS)
        with self.assertRaisesRegex(EngineError, "protein"):
            fmi_header(index, "kaiju-native-LP64-le-v1.10.3")

    def test_the_letters_of_an_index_are_metapools_or_those_of_kaiju_makedb(self):
        # all ten indexes Kaiju publishes have the 21 letters of kaiju-makedb, MetaPool's own have 22
        index = self.root / "part.fmi"
        published = b"*ACDEFGHIKLMNPQRSTVWY"
        index.write_bytes(struct.pack("<qii", 18, 2, 21) + published + b"\0" * 60)
        self.assertEqual(fmi_header(index, "kaiju-native-LP64-le-v1.10.3"), {"record_count": 2, "protein_residues": 16})
        for count, letters in ((21, b"ACDEFGHIKLMNPQRSTVWY*"), (6, b"*ACGTN"), (22, published + b"Z"),
                               (22, published), (21, published[:-1]), (22, b""), (20, published), (-1, OWN_LETTERS)):
            index.write_bytes(struct.pack("<qii", 18, 2, count) + letters)
            with self.subTest(count=count, letters=letters), self.assertRaisesRegex(EngineError, "protein index"):
                fmi_header(index, "kaiju-native-LP64-le-v1.10.3")
        index.write_bytes(b"\0" * 15)
        with self.assertRaisesRegex(EngineError, "Truncated"):
            fmi_header(index, "kaiju-native-LP64-le-v1.10.3")

    def test_import_preserves_hashes_names_and_never_replaces_version(self):
        engine = self.engine()
        package = self.root / "original"
        package.mkdir()
        (package / "index.fmi").write_bytes(struct.pack("<qii", 18, 2, 22) + OWN_LETTERS)
        (package / "nodes.dmp").write_bytes(self.nodes.read_bytes())
        (package / "names.dmp").write_text("1\t|\troot\t|\t\t|\tscientific name\t|\n")
        manifest = {"schema_version": 1, "db_id": "db-v1", "ready": True, "index_format": engine.index_format,
                    "taxonomy": {"path": "nodes.dmp", "sha256": sha256_file(package / "nodes.dmp")},
                    "names": {"path": "names.dmp", "sha256": sha256_file(package / "names.dmp")},
                    "parts": [{"id": "one", "index": "index.fmi", "sha256": sha256_file(package / "index.fmi"), "record_count": 2}],
                    "record_count": 2}
        (package / "database.json").write_text(json.dumps(manifest), encoding="utf-8")
        installed = import_database(package, self.root / "databases", engine)
        pin = DatabaseCatalog.pin(installed, engine)
        self.assertEqual((installed / "database.json").read_bytes(), (package / "database.json").read_bytes())
        with self.assertRaises(FileExistsError):
            import_database(package, self.root / "databases", engine)
        (installed / "names.dmp").write_text("modified")
        with self.assertRaisesRegex(EngineError, "names changed"):
            pin.verify(engine)
        manifest["record_count"] = 3
        (package / "database.json").write_text(json.dumps(manifest))
        with self.assertRaisesRegex(EngineError, "sum"):
            DatabaseCatalog.pin(package, engine)


if __name__ == "__main__":
    unittest.main()
