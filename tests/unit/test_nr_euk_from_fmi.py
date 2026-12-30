"""scripts/nr_euk_from_fmi.py restores the proteins of an index under a name of its own and gives the FASTA its
name once it is whole; a FASTA of that name that it has no receipt for is not touched (it was deleted)."""
import hashlib
import importlib.util
import io
import json
from contextlib import redirect_stdout
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
PROTEINS = ">p1_7\nMKV\n>p2_9\nMLY\n"


class Built(Exception):
    """The restore is over: the build of the database would begin."""


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.runtime, self.work = root / "runtime", root / "work"
        self.runtime.mkdir()
        (self.runtime / "worker-manifest.json").write_text(json.dumps({"engines_root": str(root / "store/engines/kaiju")}))
        self.fmi = root / "kaiju_db_x.fmi"
        self.fmi.write_bytes(b"an index")
        self.nodes, self.names = root / "nodes.dmp", root / "names.dmp"
        self.nodes.write_text("1\t|\t1\t|\n")
        self.names.write_text("1\t|\troot\t|\n")
        self.fasta = self.work / "kaiju_db_x.faa"
        spec = importlib.util.spec_from_file_location("nr_euk_from_fmi", ROOT / "scripts" / "nr_euk_from_fmi.py")
        self.script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.script)
        self.extracts = []

    def extract(self, argv, **options):
        out = Path(argv[argv.index("--out") + 1])
        self.extracts.append(out)
        if self.cut:
            out.write_text(PROTEINS[:9])
            return SimpleNamespace(returncode=1, stdout="", stderr="mpfmi: 1 of 2 proteins\nmpfmi: cannot write the FASTA\n")
        with out.open("x", newline="\n") as stream:        # as mpfmi: never over a file that is there
            stream.write(PROTEINS)
        self.meanwhile()
        return SimpleNamespace(returncode=0, stdout="proteins\t2\nempty_skipped\t0\nletters\t6\n", stderr="")

    def meanwhile(self):
        """What happens to the index while its proteins are read."""

    def run_script(self, *, cut=False):
        self.cut = cut
        script = self.script
        with patch("sys.argv", ["nr_euk_from_fmi.py", "--fmi", str(self.fmi), "--nodes", str(self.nodes), "--names",
                                str(self.names), "--work", str(self.work), "--db-id", "x", "--runtime", str(self.runtime),
                                "--mpfmi", "mpfmi", "--skip-memory-check"]), \
                patch.object(script, "use_hash_store"), patch.object(script, "default_hash_store"), \
                patch.object(script, "EngineRegistry"), patch.object(script, "fmi_header"), \
                patch.object(script, "info", return_value={"proteins": 2, "letters": 6, "extract_ram_gb": 0.0}), \
                patch.object(script.subprocess, "run", self.extract), \
                patch.object(script, "mem_available_gb", return_value=100.0), \
                patch.object(script, "build_database", side_effect=Built), redirect_stdout(io.StringIO()):
            script.main()

    def test_a_fasta_it_did_not_write_is_not_deleted(self):
        self.work.mkdir()
        self.fasta.write_text(">my own\nMKVLY\n")
        for receipt in (None, "{", json.dumps({"bytes": 1})):
            if receipt is not None:
                self.fasta.with_suffix(".faa.done.json").write_text(receipt)
            with self.assertRaises(SystemExit) as refused:
                self.run_script()
            self.assertIn("no receipt for it", str(refused.exception))
        self.assertEqual((self.fasta.read_text(), self.extracts), (">my own\nMKVLY\n", []))

    def test_the_fasta_has_its_name_once_it_is_whole(self):
        with self.assertRaises(SystemExit) as failed:       # in mpfmi's own words
            self.run_script(cut=True)
        self.assertEqual(str(failed.exception), "mpfmi: cannot write the FASTA")
        self.assertFalse(self.fasta.exists())
        with self.assertRaises(Built):                      # the piece left there is its own and is written anew
            self.run_script()
        self.assertEqual(self.extracts, [self.fasta.with_suffix(".faa.partial")] * 2)
        self.assertEqual([path.name for path in sorted(self.work.glob("*.faa*"))],
                         ["kaiju_db_x.faa", "kaiju_db_x.faa.done.json"])
        self.assertEqual(self.fasta.read_text(), PROTEINS)
        with self.assertRaises(Built):                      # whole, with its receipt: not restored again
            self.run_script()
        self.assertEqual(len(self.extracts), 2)
        self.fmi.write_bytes(b"a newer index of that name")
        with self.assertRaises(Built):                      # what it wrote itself for another index is replaced
            self.run_script()
        self.assertEqual(len(self.extracts), 3)
        written = self.fmi.stat().st_mtime_ns
        self.fmi.write_bytes(b"A newer index of that name")
        os.utime(self.fmi, ns=(written + 10**9, written + 10**9))
        with self.assertRaises(Built):                      # another index of the same size, too
            self.run_script()
        self.assertEqual(len(self.extracts), 4)

    def test_an_index_replaced_while_it_is_read_gives_no_proteins(self):
        self.meanwhile = lambda: self.fmi.write_bytes(b"an index still being downloaded")
        with self.assertRaises(SystemExit) as refused:
            self.run_script()
        self.assertIn("was changed while its proteins were read", str(refused.exception))
        self.assertFalse(self.fasta.exists())

    def test_a_database_of_other_files_is_not_said_to_be_the_one_asked_for(self):
        with self.assertRaises(Built):
            self.run_script()
        digests = {name: hashlib.sha256(path.read_bytes()).hexdigest()
                   for name, path in (("proteins", self.fasta), ("nodes.dmp", self.nodes), ("names.dmp", self.names))}
        folder = self.runtime / "databases/x"
        folder.mkdir(parents=True)

        def published(letters=6, **other):
            made_of = {**digests, **{name.replace("_", "."): value for name, value in other.items()}}
            (folder / "database.json").write_text(json.dumps({
                "record_count": 3, "protein_residues": letters, "provenance": {"source_sha256": made_of["proteins"]},
                "taxonomy": {"path": "nodes.dmp", "sha256": made_of["nodes.dmp"]},
                "names": {"path": "names.dmp", "sha256": made_of["names.dmp"]}}))
        for name in ("proteins", "nodes_dmp", "names_dmp"):
            published(**{name: "0" * 64})
            with self.subTest(name), self.assertRaises(SystemExit) as refused:
                self.run_script()
            self.assertIn(f"built from another file of {name.replace('_', '.')}", str(refused.exception))
        published()                                         # of the same files: its proteins are counted next
        with self.assertRaises(SystemExit) as refused:
            self.run_script()
        self.assertIn("does not contain exactly the restored proteins", str(refused.exception))
        report = self.work / "nr_euk_from_fmi.x.json"
        report.write_text("the record of the database that is there")
        self.fasta.unlink()
        published(letters=7)                                # another index: said before the hours of a restore
        with self.assertRaises(SystemExit) as refused:
            self.run_script()
        self.assertIn("was built from another index (7 letters, this one has 6)", str(refused.exception))
        self.assertEqual((len(self.extracts), report.read_text()), (1, "the record of the database that is there"))

    def test_the_probe_leaves_the_users_files_alone(self):
        self.work.mkdir()
        own = self.work / "part0001.probe.faa"
        own.write_text("mine")
        asked = []

        def kaiju(argv, **options):
            asked.append(Path(argv[argv.index("-i") + 1]).read_text())
            return SimpleNamespace(returncode=0, stdout="C\tq0\t7\t20\n", stderr="")
        with patch.object(self.script.subprocess, "run", kaiju):
            found = self.script.probe(SimpleNamespace(executable=lambda name: name), self.nodes, ["A" * 19 + "Y"],
                                      Path("part0001.fmi"), self.work)
        self.assertTrue(found["all_full_length"])
        self.assertEqual((asked, own.read_text()), ([">q0\n" + "A" * 19 + "Y\n"], "mine"))
        self.assertEqual([path.name for path in self.work.iterdir()], [own.name])


if __name__ == "__main__":
    unittest.main()
