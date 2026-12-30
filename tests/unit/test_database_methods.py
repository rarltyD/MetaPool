"""methods.json — which analysis methods a database is for."""
import json
from pathlib import Path
import tempfile
import unittest

from metapool.database import methods
from metapool.engines.kaiju.registry import sha256_file


def database(folder: Path, parts: int, pack_kind: str | None, ledger: bool = False) -> Path:
    folder.mkdir(parents=True)
    data = {"schema_version": 1, "db_id": folder.name, "ready": True,
            "parts": [{"id": f"part{n:04d}", "index": f"indices/part{n:04d}.fmi"} for n in range(1, parts + 1)]}
    if pack_kind:
        (folder / "proteins").mkdir()
        manifest = {"kind": pack_kind}
        if pack_kind.endswith("v2"):
            manifest["residue_encoding"] = "aa20-3in13-v1"
        (folder / "proteins" / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        data["protein_pack"] = {"path": "proteins/manifest.json", "sha256": "0" * 64}
    if ledger:
        data["record_ledger"] = {"path": "prepared/records.jsonl", "sha256": "0" * 64}
    (folder / "database.json").write_text(json.dumps(data), encoding="utf-8")
    return folder


class MethodsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())

    def test_methods_follow_parts_and_proteins(self):
        v2, v1 = "metapool-packed-protein-reference-v2", "metapool-packed-protein-reference-v1"
        whole = methods.describe(database(self.root / "one", 1, v1))
        self.assertEqual((whole["methods"], whole["proteins"], whole["needs"]), (["whole"], "plain", None))
        parts = methods.describe(database(self.root / "six", 6, v2))
        self.assertEqual((parts["methods"], parts["proteins"], parts["needs"]), (["parts"], "13bit", "MetaPool 1.0+"))
        self.assertIn("whole", parts["not_for"])
        self.assertEqual(methods.describe(database(self.root / "old", 3, None, ledger=True))["methods"], ["parts"])
        bare = methods.describe(database(self.root / "bare", 3, None))
        self.assertEqual(bare["methods"], [])
        self.assertIn("an early version of MetaPool", bare["not_for"]["parts"])

    def test_read_writes_once_and_again_when_the_database_changes(self):
        folder = database(self.root / "db", 3, "metapool-packed-protein-reference-v2")
        first = methods.read(folder)
        self.assertEqual(json.loads((folder / "methods.json").read_text())["database_json_sha256"],
                         sha256_file(folder / "database.json"))
        stamp = (folder / "methods.json").stat().st_mtime_ns
        self.assertEqual(methods.read(folder), first)
        self.assertEqual((folder / "methods.json").stat().st_mtime_ns, stamp)  # not written again
        data = json.loads((folder / "database.json").read_text())
        data["parts"] = data["parts"][:1]
        (folder / "database.json").write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(methods.read(folder)["methods"], ["whole"])  # an outdated description is not trusted
        (folder / "methods.json").write_text("{broken", encoding="utf-8")
        self.assertEqual(methods.read(folder)["methods"], ["whole"])

    def test_readme_says_what_the_database_is_for_and_what_built_it(self):
        """README.txt beside methods.json, for a person who opens the folder."""
        parts = database(self.root / "six", 3, "metapool-packed-protein-reference-v2")
        data = json.loads((parts / "database.json").read_text())
        data.update(index_format="kaiju-native-LP64-le-v1.10.3",
                    builder={"build_id": "1.10.3-upstream-linux-ubuntu24-v1", "upstream_commit": "a36cd21d"})
        (parts / "database.json").write_text(json.dumps(data), encoding="utf-8")
        description = methods.read(parts)
        self.assertEqual(description["built_by"]["kaiju_build"], "1.10.3-upstream-linux-ubuntu24-v1")
        text = (parts / "README.txt").read_text(encoding="utf-8")
        self.assertIn("3 parts of ONE protein database", text)
        self.assertIn("indices/part0003.fmi", text)
        self.assertIn("Do NOT give a single part index to plain kaiju", text)
        self.assertIn("By parts (MetaPool)", text)
        self.assertIn("1.10.3-upstream-linux-ubuntu24-v1 (upstream commit a36cd21d)", text)
        self.assertIn("MetaPool 1.0+", text)
        whole = database(self.root / "one", 1, None)
        imported = json.loads((whole / "database.json").read_text())
        imported.update(provenance={"kind": "imported-kaiju-index"}, builder={"build_id": "upstream-x"})
        (whole / "database.json").write_text(json.dumps(imported), encoding="utf-8")
        methods.read(whole)
        text = (whole / "README.txt").read_text(encoding="utf-8")
        self.assertIn("One whole Kaiju index (indices/part0001.fmi)", text)
        self.assertIn("Whole index (Kaiju)", text)
        self.assertIn("made outside MetaPool, imported and checked with the Kaiju build upstream-x", text)
        self.assertNotIn("Do NOT", text)

    def test_a_schema_1_description_is_written_again_with_the_readme(self):
        folder = database(self.root / "old", 3, "metapool-packed-protein-reference-v2")
        old = dict(methods.describe(folder), schema_version=1)
        del old["built_by"]
        (folder / "methods.json").write_text(json.dumps(old), encoding="utf-8")
        self.assertEqual(methods.read(folder)["schema_version"], 2)
        self.assertTrue((folder / "README.txt").is_file())

    def test_catalogue_entries_of_older_workers_and_executions(self):
        self.assertEqual(methods.methods_of(None, 1), ["whole"])
        self.assertEqual(methods.methods_of(None, 4), ["parts"])
        self.assertEqual(methods.methods_of({"methods": []}, 4), [])
        self.assertEqual([methods.execution_for(m, s) for m, s in (("whole", "mem"), ("parts", "mem"), ("parts", "greedy"))],
                         ["monolithic", "mem_replay", "greedy_replay"])


if __name__ == "__main__":
    unittest.main()
