"""Shared packed protein references: built once per exact source files."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from metapool.results.mem_replay import MemReplayError
import random
from metapool.results import packed_reference, residue_codec as codec
from metapool.results.packed_reference import (SUFFIXES, PackWriter, cached_packed_reference,
                                               database_packed_reference, write_part_fasta)


class CachedPackedReferenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.write_sources({"a": [("p_110", "ACDEFGHIK")], "b": [("q_210", "LMNPQRSTVWY"), ("r_111", "ACD")]})

    def write_sources(self, parts):
        ledger, self.fastas, ordinal = [], {}, 0
        for part, records in parts.items():
            path = self.root / f"{part}.faa"
            path.write_bytes(b"".join(f">{token}\n{sequence}\n".encode() for token, sequence in records))
            self.fastas[part] = path
            for local, (token, sequence) in enumerate(records):
                ordinal += 1
                ledger.append(dict(ordinal=ordinal, local_ordinal=local, part_id=part, header=token,
                                   taxid=int(token.rsplit("_", 1)[1]), residues=len(sequence),
                                   record_sha256=hashlib.sha256(f">{token}\n{sequence}\n".encode()).hexdigest()))
        self.ledger, self.nodes = self.root / "records.jsonl", self.root / "nodes.dmp"
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in ledger), encoding="ascii")
        self.nodes.write_text("1\t|\t1\t|\n100\t|\t1\t|\n200\t|\t1\t|\n110\t|\t100\t|\n111\t|\t100\t|\n210\t|\t200\t|\n",
                              encoding="ascii")

    def cached(self):
        return cached_packed_reference(self.fastas, self.ledger, self.nodes, self.root / "cache")

    def test_a_taxonomy_row_that_kaiju_passes_over_is_refused(self):
        """Kaiju reads the digits at the beginning of a row and passes over a row that begins otherwise, so its tree
        would be another one; every reader here takes such a row, so the file is refused instead."""
        plain = self.nodes.read_text(encoding="ascii")
        for bad in (" 210\t|\t200\t|", "\t210\t|\t200\t|", "x210\t|\t200\t|"):
            self.nodes.write_text(plain.replace("210\t|\t200\t|", bad), encoding="ascii")
            with self.assertRaises(MemReplayError) as refused:
                packed_reference.taxonomy_kaiju_reads(self.nodes)
            self.assertIn("does not stand at its beginning", str(refused.exception))
            shutil.rmtree(self.root / "cache", ignore_errors=True)
            with self.assertRaises(MemReplayError):
                self.cached()
        self.nodes.write_text(plain.replace("210\t|\t200\t|", "210\t|\t200\t|\n\n"), encoding="ascii")
        packed_reference.taxonomy_kaiju_reads(self.nodes)       # an empty row Kaiju passes over too
        self.nodes.write_text(plain, encoding="ascii")
        packed_reference.taxonomy_kaiju_reads(self.nodes)
        self.assertEqual(self.cached().records, 3)
        self.nodes.write_bytes(b"1\t|\t1\t|" + b" " * (1 << 22))      # a file of one row is not read into memory whole
        with self.assertRaises(MemReplayError) as refused:
            packed_reference.taxonomy_kaiju_reads(self.nodes, limits=packed_reference.ReplayLimits(max_line_bytes=1024))
        self.assertIn("exceeds the supported bound", str(refused.exception))
        self.nodes.write_text(plain, encoding="ascii")

    def test_second_job_reuses_the_folder_without_rebuilding(self):
        first = self.cached()
        seq = first.folder / "b.seq"
        before = seq.stat().st_mtime_ns, seq.stat().st_ino
        second = self.cached()
        self.assertEqual((second.path, second.sha256, second.records), (first.path, first.sha256, 3))
        self.assertEqual((seq.stat().st_mtime_ns, seq.stat().st_ino), before)
        self.assertEqual(second.text("b", 0, 2, 3), b"NPQ")
        self.assertEqual(second.record("b", 1), (3, "r_111", 3, 111))

    def test_changed_cache_file_is_set_aside_and_rebuilt(self):
        first = self.cached()
        (first.folder / "b.seq").write_bytes(b"X" * (first.folder / "b.seq").stat().st_size)
        second = self.cached()
        second.verify()
        self.assertEqual(second.text("b", 0, 0, 2), b"LM")
        self.assertEqual(len(list((self.root / "cache").glob("*.set-aside-*"))), 1)

    def test_a_pack_that_another_job_has_mended_meanwhile_stays(self):
        """Two jobs found it damaged; the slower one set the new pack aside, and the other had lost it."""
        first, mended = self.cached(), []
        (first.folder / "b.seq").write_bytes(b"X")

        real, waiting = packed_reference.set_aside, [True]

        def slower(folder, seen):
            if waiting:                 # this job found the damage too, and comes to it when another one has mended all
                waiting.clear()
                mended.append(self.cached().path.stat().st_ino)
            return real(folder, seen)
        with patch.object(packed_reference, "set_aside", slower):
            second = self.cached()
        self.assertEqual(([second.path.stat().st_ino], second.path), (mended, first.path))
        self.assertEqual(len(list((self.root / "cache").glob("*.set-aside-*"))), 1)

    def test_every_look_at_the_pack_finds_a_file_changed_since_the_last(self):
        # a pack read once is only looked at, four times a chunk; what is wrong with it is found as before
        from metapool.engines.kaiju import registry
        settled = patch.object(registry.time, "time_ns", return_value=time.time_ns() + 10 * registry.STABLE_NS)
        with settled:
            pack = self.cached()
            pack.verify()
            read, original = [], registry._read_sha256

            def reading(path, *checks, **options):
                read.append(Path(path).name)
                return original(path, *checks, **options)
            with patch.object(registry, "_read_sha256", reading):
                pack.verify()
                self.assertEqual(read, [])
                files = pack.files()
                self.assertEqual(files[0], pack.path)
                self.assertIn(pack.folder / "b.seq", files)
                self.assertIn(pack.folder / "taxonomy.sqlite", files)
                self.assertIn(self.ledger.resolve(), [path.resolve() for path in files])  # a source is pinned too
                self.assertEqual(len(files), len(set(files)))
                for path in files:
                    if not path.stat().st_size:
                        continue
                    whole = path.read_bytes()
                    for change in ("changed", "cut", "gone"):
                        with self.subTest(file=path.name, change=change):
                            if change == "changed":
                                path.write_bytes(bytes([whole[0] ^ 1]) + whole[1:])
                            elif change == "cut":
                                path.write_bytes(whole[:-1])
                            else:
                                path.unlink()
                            with self.assertRaises((MemReplayError, FileNotFoundError)):
                                pack.verify()
                            path.write_bytes(whole)
                    pack.verify()

    def test_a_cut_or_empty_manifest_or_missing_file_is_rebuilt(self):
        # none of these may fail every later job of the database
        for damage in ("empty", "cut", "not-an-object", "missing-file"):
            with self.subTest(damage=damage):
                # Own cache per case: Windows cannot rename a folder whose pack a
                # previous case still maps.
                cached = lambda: cached_packed_reference(self.fastas, self.ledger, self.nodes, self.root / damage)
                first = cached()
                manifest = first.folder / "manifest.json"
                if damage == "empty":
                    manifest.write_bytes(b"")
                elif damage == "cut":
                    manifest.write_bytes(manifest.read_bytes()[:20])
                elif damage == "not-an-object":
                    manifest.write_text("[]", encoding="utf-8")
                else:
                    (first.folder / "b.seq").unlink()
                second = cached()
                second.verify()
                self.assertEqual(second.text("b", 0, 0, 2), b"LM")

    def test_the_pack_of_another_database_under_this_one_s_name_is_set_aside(self):
        """Its folder copied by hand, whole and sound: the order of the proteins in it is another database's."""
        whole = self.ledger.read_text(encoding="ascii")
        mine = self.cached().folder
        rows = [json.loads(line) for line in whole.splitlines()]
        rows[0]["note"] = "another ledger"
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="ascii")
        theirs = self.cached().folder
        self.assertNotEqual(mine, theirs)
        shutil.rmtree(theirs)
        shutil.copytree(mine, theirs)
        again = self.cached()
        self.assertEqual(again.folder, theirs)
        again.verify()
        pins = {pin["sha256"] for pin in json.loads((theirs / "manifest.json").read_text(encoding="utf-8"))["source_files"]}
        self.assertIn(hashlib.sha256(self.ledger.read_bytes()).hexdigest(), pins)

    def test_interrupted_build_without_manifest_is_set_aside(self):
        folder = self.cached().folder
        (folder / "manifest.json").unlink()
        self.assertEqual(self.cached().folder, folder)
        self.assertEqual(len(list((self.root / "cache").glob("*.set-aside-*"))), 1)

    def test_the_pack_another_job_publishes_in_this_instant_stays(self):
        """Published between two looks at the folder, it was set aside while that job read it."""
        look, theirs = packed_reference.folder_id, []

        def looked(folder):
            answer = look(folder)
            if not theirs:
                theirs.append(None)
                theirs[0] = self.cached()
            return answer
        with patch.object(packed_reference, "folder_id", looked):
            mine = self.cached()
        self.assertEqual(mine.folder, theirs[0].folder)
        theirs[0].verify()
        self.assertEqual([path.name for path in (self.root / "cache").iterdir()], [mine.folder.name])

    def test_other_database_files_get_another_folder(self):
        first = self.cached()
        self.write_sources({"a": [("p_110", "ACDEFGHIKL")], "b": [("q_210", "LMNPQRSTVWY"), ("r_111", "ACD")]})
        second = self.cached()
        self.assertNotEqual(second.folder, first.folder)
        self.assertEqual(second.part_counts("a"), (1, 10))

    def test_pack_is_built_under_a_private_name_and_published_whole(self):
        first = self.cached()
        self.assertEqual(list((self.root / "cache").glob(".*partial*")), [])
        manifest = json.loads(first.path.read_text(encoding="utf-8"))
        self.assertTrue(all(not Path(pin["path"]).is_absolute() for pin in manifest["files"]))
        # Another job publishes the same folder while this one is still building.
        (first.folder / "manifest.json").unlink()
        real_replace = os.replace
        def published_first(staging, folder):
            shutil.copytree(staging, folder)
            real_replace(staging, folder)
        with patch("metapool.results.packed_reference.os.replace", side_effect=published_first):
            second = self.cached()
        self.assertEqual(second.folder, first.folder)
        second.verify()
        self.assertEqual(list((self.root / "cache").glob(".*partial*")), [])
        self.assertEqual(second.text("b", 0, 0, 2), b"LM")

    def test_failed_build_leaves_no_partial_folder(self):
        self.write_sources({"a": [("p_110", "ACDXZ")]})
        with self.assertRaises(MemReplayError):
            self.cached()
        self.assertEqual(list((self.root / "cache").iterdir()), [])

    def test_invalid_residues_are_still_rejected(self):
        for sequence, message in (("ACDXZ", "20 canonical"), ("AC1D", "Unsupported prepared sequence"),
                                  ("ACDÉ", "ASCII")):
            self.write_sources({"a": [("p_110", sequence)]})
            with self.assertRaisesRegex(MemReplayError, message):
                self.cached()


class PackWriterTests(CachedPackedReferenceTests):
    """A database's own pack (written by the builder) holds the same bytes as the
    cache built from the part FASTA files and the ledger."""
    def own_pack(self, records, flush_bytes=1):
        writer = PackWriter(self.root / "proteins", list(records))
        writer.FLUSH_BYTES = flush_bytes
        ordinal = 0
        for part, rows in records.items():
            for token, raw in rows:
                ordinal += 1
                residues = len(raw.split(b"\n", 1)[1].translate(None, b" \t\r\n"))
                writer.add(part, ordinal, token, int(token.rsplit("_", 1)[1]), raw, residues)
        return writer.finish(self.nodes)

    def test_own_pack_equals_the_cached_pack(self):
        records = {"a": [("p_110", b">p_110 one\nACDEF\nghik\n")],
                   "b": [("q_210", b">q_210\nLMNPQRSTVWY\n"), ("r_111", b">r_111\nA C\tD\r\n")]}
        for part, rows in records.items():
            (self.root / f"{part}.faa").write_bytes(b"".join(raw for _, raw in rows))
        ledger, ordinal = [], 0
        for part, rows in records.items():
            for local, (token, raw) in enumerate(rows):
                ordinal += 1
                residues = len(raw.split(b"\n", 1)[1].translate(None, b" \t\r\n"))
                ledger.append(dict(ordinal=ordinal, local_ordinal=local, part_id=part, header=token,
                                   taxid=int(token.rsplit("_", 1)[1]), residues=residues,
                                   record_sha256=hashlib.sha256(raw).hexdigest()))
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in ledger), encoding="ascii")
        cached = self.cached()
        manifest = self.own_pack(records)
        self.assertEqual(manifest["parts"], {"a": {"records": 1, "residues": 9}, "b": {"records": 2, "residues": 14}})
        for part in records:
            for suffix in SUFFIXES:
                self.assertEqual((self.root / "proteins" / f"{part}.{suffix}").read_bytes(),
                                 (cached.folder / f"{part}.{suffix}").read_bytes(), f"{part}.{suffix}")
        path = self.root / "proteins" / "manifest.json"
        own = database_packed_reference(path, hashlib.sha256(path.read_bytes()).hexdigest(), ("a", "b"))
        self.assertEqual(own.text("a", 0, 0), b"ACDEFGHIK")
        self.assertEqual(own.record("b", 1), (3, "r_111", 3, 111))
        self.assertEqual(own.lineage(111), cached.lineage(111))

    def test_letters_outside_the_20_amino_acids_abandon_the_pack(self):
        self.assertIsNone(self.own_pack({"a": [("p_110", b">p_110\nACDXZ\n")], "b": [("q_210", b">q_210\nLMN\n")]}))
        self.assertFalse((self.root / "proteins").exists())

    def test_taxonomy_the_replay_cannot_read_abandons_the_pack(self):
        self.nodes.write_text("1\t|\t1\t|\n110\t|\t999\t|\n", encoding="ascii")
        self.assertIsNone(self.own_pack({"a": [("p_110", b">p_110\nACD\n")]}))
        self.assertFalse((self.root / "proteins").exists())



class PackedResiduesTests(unittest.TestCase):
    """Pack v2 (13-bit residues): the same proteins as the plain pack."""
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)  # Windows: mapped files
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.nodes = self.root / "nodes.dmp"
        self.nodes.write_text("1\t|\t1\t|\n110\t|\t1\t|\n210\t|\t1\t|\n", encoding="ascii")
        rng = random.Random(7)
        self.records = {"a": [], "b": []}
        for ordinal in range(1, 61):
            taxid = rng.choice((110, 210))
            sequence = "".join(rng.choice(codec.ALPHABET.decode()) for _ in range(rng.randint(1, 70)))
            self.records[rng.choice("ab")].append((ordinal, f"x{ordinal}_{taxid}", taxid, sequence))

    def pack(self, folder, encoding):
        writer = PackWriter(self.root / folder, ["a", "b"], encoding=encoding)
        writer.FLUSH_BYTES = 40
        rows = sorted((row[0], part, row) for part, listed in self.records.items() for row in listed)
        for _, part, (ordinal, token, taxid, sequence) in rows:
            writer.add(part, ordinal, token, taxid, f">{token}\n{sequence}\n".encode(), len(sequence))
        manifest = writer.finish(self.nodes)
        writer._close()  # a second close (split_prepared's finally) changes nothing
        path = self.root / folder / "manifest.json"
        return manifest, database_packed_reference(path, hashlib.sha256(path.read_bytes()).hexdigest(), ("a", "b"))

    def test_same_proteins_and_files_except_the_residues(self):
        plain_manifest, plain = self.pack("plain", "plain")
        manifest, packed = self.pack("packed", codec.ENCODING)
        self.assertEqual(manifest["kind"], "metapool-packed-protein-reference-v2")
        self.assertEqual(manifest["residue_encoding"], codec.ENCODING)
        self.assertEqual(manifest["parts"], plain_manifest["parts"])
        for part in ("a", "b"):
            letters = (self.root / "plain" / f"{part}.seq").read_bytes()
            self.assertEqual((self.root / "packed" / f"{part}.r13").read_bytes(), codec.encode(letters))
            self.assertFalse((self.root / "packed" / f"{part}.seq").exists())
            for suffix in ("off", "ord", "tax", "names", "noff"):
                self.assertEqual((self.root / "packed" / f"{part}.{suffix}").read_bytes(),
                                 (self.root / "plain" / f"{part}.{suffix}").read_bytes())
            for local, (_, _, _, sequence) in enumerate(self.records[part]):
                self.assertEqual(packed.record(part, local), plain.record(part, local))
                for position in range(len(sequence) + 1):
                    self.assertEqual(packed.text(part, local, position), sequence[position:].encode())
                    self.assertEqual(packed.text(part, local, position, 5), plain.text(part, local, position, 5))
            self.assertEqual(write_part_fasta(self.root / "packed", part, self.root / f"{part}.v2.faa"),
                             write_part_fasta(self.root / "plain", part, self.root / f"{part}.v1.faa"))
            self.assertEqual((self.root / f"{part}.v2.faa").read_bytes(), (self.root / f"{part}.v1.faa").read_bytes())

    def test_only_new_native_builds_read_13_bit_residues(self):
        from types import SimpleNamespace
        from metapool.results.packed_reference import native_reads, pack_encoding
        _, plain = self.pack("plain", "plain")
        _, packed = self.pack("packed", codec.ENCODING)
        old, new = (SimpleNamespace(root=Path("/x") / name) for name in ("mpmem-v2-linux-ubuntu24-v1",
                                                                         "mpmem-v3-linux-ubuntu24-v1"))
        self.assertEqual((pack_encoding(plain.path), pack_encoding(packed.path)), ("plain", codec.ENCODING))
        self.assertTrue(native_reads("plain", old) and native_reads("plain", None)
                        and native_reads(codec.ENCODING, new))
        self.assertFalse(native_reads(codec.ENCODING, old) or native_reads(codec.ENCODING, None))

    def test_a_failed_flush_is_not_repeated_by_the_second_close(self):
        writer = PackWriter(self.root / "failing", ["a", "b"], encoding=codec.ENCODING)
        writer.add("a", 1, "x1_110", 110, b">x1_110\nACDE\n", 4)
        writer.add("b", 2, "x2_210", 210, b">x2_210\nWY\n", 2)
        calls = []

        def broken(data):
            calls.append(bytes(data))
            raise ValueError("first failure")
        writer.encoders["a"].write = broken
        with self.assertRaisesRegex(ValueError, "first failure"):
            writer.finish(self.nodes)
        writer._close()  # split_prepared's finally: nothing again, no second error
        self.assertEqual(calls, [b"ACDE"])

    def test_jobs_refuse_old_native_tools_only_when_they_would_run(self):
        from types import SimpleNamespace
        from metapool.runtime.jobs import JobController, JobError
        self.pack("packed", codec.ENCODING)
        database = SimpleNamespace(protein_pack=self.root / "packed" / "manifest.json")
        greedy = SimpleNamespace(mode="greedy_replay")
        old, new = (SimpleNamespace(root=Path("/x") / name) for name in ("mpgreedy-v2-linux-ubuntu24-v1",
                                                                         "mpgreedy-v3-linux-ubuntu24-v1"))
        native = SimpleNamespace(frontier_sessions=True, frontier_protocol="metapool-frontier-v3",
                                 greedy_frontier_protocol="metapool-frontier-v3")
        python = SimpleNamespace(frontier_sessions=False)
        check = JobController._check_native_residues
        with patch("metapool.results.greedy_native.native_supported", lambda adapter: adapter is native):
            with self.assertRaisesRegex(JobError, "three per 13 bits"):
                check(SimpleNamespace(mem_v2=None, greedy_native=old), greedy, database, False, native)
            check(SimpleNamespace(mem_v2=None, greedy_native=new), greedy, database, False, native)
            check(SimpleNamespace(mem_v2=None, greedy_native=old), greedy, database, False, python)  # Python Greedy
            check(SimpleNamespace(mem_v2=None, greedy_native=None), greedy, database, False, native)
            with self.assertRaisesRegex(JobError, "mpmem"):
                check(SimpleNamespace(mem_v2=SimpleNamespace(root=Path("/x/mpmem-v2-linux-ubuntu24-v1"))),
                      SimpleNamespace(mode="mem_replay"), database, True, native)
            check(SimpleNamespace(mem_v2=SimpleNamespace(root=Path("/x/mpmem-v3-linux-ubuntu24-v1"))),
                  SimpleNamespace(mode="mem_replay"), database, True, native)

    def test_a_damaged_or_mixed_residue_file_is_refused(self):
        self.pack("packed", codec.ENCODING)
        folder = self.root / "packed"
        (folder / "a.seq").write_bytes(b"A")
        with self.assertRaises(MemReplayError):
            write_part_fasta(folder, "a", self.root / "x.faa")
        (folder / "a.seq").unlink()
        data = (folder / "a.r13").read_bytes()
        (folder / "a.r13").write_bytes(data[:-1])
        with self.assertRaises(MemReplayError):
            write_part_fasta(folder, "a", self.root / "x.faa")
        path = folder / "manifest.json"
        with self.assertRaises(MemReplayError):  # pinned: the cut file fails its SHA-256
            database_packed_reference(path, hashlib.sha256(path.read_bytes()).hexdigest(), ("a", "b"))


if __name__ == "__main__":
    unittest.main()
