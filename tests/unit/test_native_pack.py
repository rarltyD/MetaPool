"""mppack, the split, part FASTA and restore of the disk-saving build in native code (database/native_pack).

The native binary itself is compared with the Python byte for byte in WSL (tests/runtime/check_native_pack.py).
Here: how its answers and refusals are read, Stop, and the whole build with mppack stood in for by a fake that does
the Python's work into the same files — the database must be the one the Python builds."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from metapool.database import native_pack
from metapool.database.format import OWN_LETTERS
from metapool.database.manager import PreparedFormatError, split_prepared
from metapool.results.packed_reference import restore_prepared_fasta, write_part_fasta

PROTEINS = (b">a_10\nACDEFGHIK\n>b_20\nWY\n>c_10\nMNPQRST\n>d_20\nAC\n>a_10\nACDEFGHIK\n"
            b">e_10\nVVVVVVVVVVVV\n>f_20\nKL\n")


class FakeProcess:
    def __init__(self, returncode=0, out="", err="", timeouts=0):
        self.returncode, self.out, self.err, self.timeouts, self.killed = returncode, out, err, timeouts, False

    def communicate(self, timeout=None):
        if self.timeouts:
            self.timeouts -= 1
            raise subprocess.TimeoutExpired("mppack", timeout)
        return self.out, self.err

    def kill(self):
        self.killed = True
        self.timeouts = 0


class RunTests(unittest.TestCase):
    def run_with(self, process, check=None):
        with mock.patch.object(native_pack.subprocess, "Popen", return_value=process):
            return native_pack._run(["mppack", "fasta"], check)

    def test_answers_and_refusals(self):
        self.assertEqual(self.run_with(FakeProcess(out='{"records": 1}')), '{"records": 1}')
        for kind in ("PreparedFormatError", "ValueError"):
            with self.subTest(kind=kind), self.assertRaises(native_pack.Refusal) as caught:
                self.run_with(FakeProcess(2, err=f"{kind}: Protein record 1 (>x) is not in Kaiju's prepared form\n"))
            self.assertEqual((caught.exception.kind, caught.exception.message),
                             (kind, "Protein record 1 (>x) is not in Kaiju's prepared form"))
        with self.assertRaisesRegex(OSError, "mppack fasta failed .exit 2.: PackError: cannot open"):
            self.run_with(FakeProcess(2, err="PackError: cannot open x"))

    def test_stop_ends_the_process(self):
        process = FakeProcess(timeouts=3)

        def stop():
            raise RuntimeError("Database building was cancelled")
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            self.run_with(process, stop)
        self.assertTrue(process.killed)

    def test_no_package_beside_the_engine(self):
        with tempfile.TemporaryDirectory() as folder:
            engine = mock.Mock(root=Path(folder) / "engines" / "kaiju" / "1.10.3-upstream")
            self.assertIsNone(native_pack.find(engine))

    def test_only_the_pinned_build_is_taken(self):
        # a package that matches its own manifest is not enough; the manifest must be the pinned one
        from metapool.results.kaiju_outputs import PostprocessError
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            engine = mock.Mock(root=data / "engines" / "kaiju" / "1.10.3-upstream")
            root = data / "tools" / "metapool" / native_pack.BUILD_ID
            (root / "bin").mkdir(parents=True)
            (root / "bin" / "mppack").write_bytes(b"another build")
            (root / "tools.json").write_text(json.dumps({"schema_version": 1, "kind": native_pack.KIND, "files": {
                "bin/mppack": hashlib.sha256(b"another build").hexdigest()}}), encoding="utf-8")
            with self.assertRaisesRegex(PostprocessError, "manifest changed"):
                native_pack.find(engine)
            pin = hashlib.sha256((root / "tools.json").read_bytes()).hexdigest()
            with mock.patch.object(native_pack, "MANIFEST_SHA256", pin):
                self.assertEqual(native_pack.find(engine), root / "bin" / "mppack")
                (root / "bin" / "mppack").write_bytes(b"changed")
                with self.assertRaisesRegex(PostprocessError, "file changed"):
                    native_pack.find(engine)

    def test_the_pin_is_the_newest_packages_lock(self):
        root = Path(__file__).resolve().parents[2]
        locks = sorted(root.glob("vendor/metapool-linux-packages-v*/linux-packages-lock.json"),
                       key=lambda path: int(path.parent.name.rsplit("v", 1)[1]))
        self.assertTrue(locks)
        tool = json.loads(locks[-1].read_text(encoding="utf-8"))["tools"]["mppack"]
        self.assertEqual((tool["path"], tool["manifest_sha256"]),
                         ("tools/metapool/" + native_pack.BUILD_ID, native_pack.MANIFEST_SHA256))


def fake_mppack(argv, check=None, nodes=None):
    """mppack's three commands done by the Python into the same files and answers (the stand-in of this test).
    The split gets the taxonomy's taxids (--known, v2) and splits with a flat taxonomy of them, as mppack knows only
    which taxa exist. nodes: another nodes.dmp for the stand-in's own split instead."""
    argv = [str(part) for part in argv]
    command, options = argv[1], dict(zip(argv[2::2], argv[3::2]))
    if command == "fasta":
        return json.dumps(write_part_fasta(Path(options["--pack"]), options["--part"], Path(options["--out"])))
    if command == "restore":
        return json.dumps(restore_prepared_fasta(Path(options["--pack"]), options["--ids"].split(","),
                                                 Path(options["--out"])))
    fasta, ids, pack = Path(options["--fasta"]), options["--ids"].split(","), Path(options["--pack"])
    with tempfile.TemporaryDirectory() as folder:
        if nodes is None:
            known = [int(line) for line in Path(options["--known"]).read_text(encoding="ascii").split()]
            nodes = Path(folder) / "flat-nodes.dmp"
            nodes.write_text("".join(f"{taxid}\t|\t1\t|\n" for taxid in sorted(set(known) | {1})), encoding="utf-8")
        python = split_prepared(fasta, Path(nodes), Path(folder) / "split", len(ids),
                                pack=Path(folder) / "pack", part_files=False)
        for part in ids:
            for suffix in ("r13", "off", "ord", "tax", "names", "noff"):
                shutil.copyfile(Path(folder) / "pack" / f"{part}.{suffix}", pack / f"{part}.{suffix}")
    first = {}
    for number, header in enumerate((line for line in fasta.read_bytes().split(b"\n") if line.startswith(b">")), 1):
        token = header[1:].decode()
        first.setdefault(int(token.rsplit("_", 1)[1]), (number, token))
    facts = {"schema_version": 1, "records": python["record_count"],
             "max_residues": python["pack"]["max_protein_residues"],
             "max_record_bytes": python["pack"]["max_record_bytes"],
             "source_sha256": hashlib.sha256(fasta.read_bytes()).hexdigest(),
             "parts": [{"id": part["id"], "record_count": part["record_count"],
                        "protein_residues": part["protein_residues"],
                        "names_bytes": int.from_bytes((pack / f"{part['id']}.noff").read_bytes()[-8:], "little"),
                        "prepared_sha256": part["prepared_sha256"]} for part in python["parts"]]}
    Path(options["--facts"]).write_text(json.dumps(facts), encoding="utf-8")
    Path(options["--taxa"]).write_text("".join(f"{taxid}\t{record}\t{token}\n"
                                               for taxid, (record, token) in sorted(first.items())), encoding="ascii")
    return ""


class NativeSplitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.nodes = self.root / "nodes.dmp"
        self.nodes.write_text("1\t|\t1\t|\n10\t|\t1\t|\n20\t|\t1\t|\n", encoding="utf-8")
        self.proteins = self.root / "reference.faa"
        self.proteins.write_bytes(PROTEINS)

    def split(self, name, **kwargs):
        return split_prepared(self.proteins, self.nodes, self.root / name / "split", 3, pack=self.root / name / "pack",
                              part_files=False, **kwargs)

    @staticmethod
    def files(pack: Path) -> dict:
        return {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted(pack.iterdir())}

    def test_the_split_with_mppack_is_the_python_split(self):
        python = self.split("python")
        with mock.patch.object(native_pack, "_run", side_effect=fake_mppack):
            native = self.split("native", pack_tool="mppack")
        self.assertEqual(native["split_tool"], native_pack.BUILD_ID)
        self.assertIsNone(python["split_tool"])
        for key in ("record_count", "protein_residues", "parts", "source_sha256", "partition_rule", "pack"):
            self.assertEqual(native[key], python[key], key)
        self.assertEqual(self.files(self.root / "native" / "pack"), self.files(self.root / "python" / "pack"))
        self.assertEqual(sorted(path.name for path in self.root.iterdir() if path.name.startswith(".mppack")), [])

    def test_its_refusals_are_the_python_ones(self):
        cases = ((native_pack.Refusal("PreparedFormatError", "Protein record 1 (>x) is not ..."), PreparedFormatError),
                 (native_pack.Refusal("ValueError", "Invalid taxid in prepared protein x_0"), ValueError))
        for refusal, expected in cases:
            with self.subTest(kind=refusal.kind), mock.patch.object(native_pack, "_run", side_effect=refusal), \
                    self.assertRaises(expected) as caught:
                self.split("refused-" + refusal.kind, pack_tool="mppack")
            self.assertEqual(str(caught.exception), refusal.message)

    def test_an_input_read_otherwise_than_it_was_pinned_is_refused(self):
        def other_bytes(argv, check=None):
            answer = fake_mppack(argv, check)
            options = dict(zip([str(a) for a in argv[2::2]], [str(a) for a in argv[3::2]]))
            facts = json.loads(Path(options["--facts"]).read_text(encoding="utf-8"))
            facts["source_sha256"] = "0" * 64
            Path(options["--facts"]).write_text(json.dumps(facts), encoding="utf-8")
            return answer
        with mock.patch.object(native_pack, "_run", side_effect=other_bytes), \
                self.assertRaisesRegex(ValueError, "changed during splitting"):
            self.split("changed", pack_tool="mppack")

    def test_a_taxon_without_lineage_is_refused_as_the_python_refuses_it(self):
        good = self.root / "good-nodes.dmp"
        shutil.copyfile(self.nodes, good)
        self.nodes.write_text("1\t|\t1\t|\n10\t|\t1\t|\n20\t|\t99\t|\n", encoding="utf-8")  # 20's parent is missing
        with self.assertRaises(ValueError) as python:
            self.split("python")
        # mppack finds taxon 20 in nodes.dmp; its broken lineage is _split_native's to find
        with mock.patch.object(native_pack, "_run", side_effect=lambda argv, check=None: fake_mppack(argv, check, good)), \
                self.assertRaises(ValueError) as native:
            self.split("native", pack_tool="mppack")
        self.assertEqual(str(native.exception), str(python.exception))


class NativeLeanBuildTests(unittest.TestCase):
    """The whole disk-saving build with mppack publishes the database the Python publishes."""

    def setUp(self):
        from metapool.engines.kaiju.registry import EngineRegistry, sha256_file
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
                "upstream_commit": "a" * 40, "build_kind": "upstream", "patchset": None, "platform": "linux",
                "adapter_protocol": "kaiju-dna-v1", "index_format": "kaiju-native-LP64-le-v1.10.3",
                "executables": {"kaiju": {"path": "kaiju", "sha256": sha256_file(folder / "kaiju")}}}
        (folder / "engine.json").write_text(json.dumps(data), encoding="utf-8")
        self.engine = EngineRegistry(folder.parent).pin("test")

        class HeaderOnlyBuilder:  # an FMI header of the records plus the SHA-256 of the FASTA it was given
            def __init__(self, *_):
                pass

            def build_index(self, *, proteins, prefix, after_mkbwt=None, **_):
                import struct
                from metapool.database.manager import prepared_records
                records = list(prepared_records(proteins))
                digest = hashlib.sha256(Path(proteins).read_bytes()).digest()
                if after_mkbwt is not None:
                    after_mkbwt()
                index = Path(str(prefix) + ".fmi")
                index.parent.mkdir(parents=True, exist_ok=True)
                index.write_bytes(struct.pack("<qii", sum(r[3] for r in records) + len(records), len(records), 22)
                                  + OWN_LETTERS + digest)
                return index
        self.builder = HeaderOnlyBuilder

    def build(self, name, **kwargs):
        from metapool.database.lean_build import build_database_lean
        with mock.patch("metapool.database.lean_build.KaijuAdapter", self.builder):
            return build_database_lean(self.engine, self.proteins, self.nodes, self.root / name / "db-v1", "db-v1", 3,
                                       names=self.names, **kwargs)

    def test_the_database_is_the_one_the_python_builds(self):
        python = self.build("python", pack_tool=None)
        calls = []

        def recorded(argv, check=None):
            calls.append(str(argv[1]))
            return fake_mppack(argv, check)
        with mock.patch.object(native_pack, "_run", side_effect=recorded):
            native = self.build("native", pack_tool="mppack")
        self.assertEqual(calls, ["split", "fasta", "fasta", "fasta"])
        for folder in ("indices", "proteins"):
            self.assertEqual(NativeSplitTests.files(native / folder), NativeSplitTests.files(python / folder), folder)
        built = json.loads((native / "database.json").read_text(encoding="utf-8"))
        reference = json.loads((python / "database.json").read_text(encoding="utf-8"))
        self.assertEqual(built["parts"], reference["parts"])
        # the provenance says which code split the proteins and wrote the part files
        self.assertEqual((built["provenance"]["split_tool"], built["provenance"]["part_files_tool"]),
                         (native_pack.BUILD_ID, native_pack.BUILD_ID))
        self.assertEqual((reference["provenance"]["split_tool"], reference["provenance"]["part_files_tool"]),
                         (None, None))

    def test_no_package_beside_the_engine_keeps_the_python(self):
        with mock.patch.object(native_pack, "_run", side_effect=AssertionError("mppack was run")):
            self.build("auto")  # "auto": no mppack beside this test engine


if __name__ == "__main__":
    unittest.main()
