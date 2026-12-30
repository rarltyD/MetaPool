"""Bounded replay guards using small complete synthetic worker streams.

These are behavior tests, not a Kaiju differential equivalence certificate.
Native comparisons are saved by the separate Linux integration harness.
"""
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from metapool.core.models import KaijuProfile
from metapool.database.format import OWN_LETTERS
from metapool.engines.kaiju.output import parse_results
from metapool.results import greedy_replay as greedy
from metapool.results.packed_reference import prepare_packed_reference as prepare_reference

ALPHABET = "ACDEFGHIKLMNPQRSTVWY"


class FakeAdapter:
    def __init__(self, records, *, corrupt=None, reject=False):
        self.records, self.corrupt, self.reject = records, corrupt, reject
        self.calls = []
        self.engine = SimpleNamespace(index_format="kaiju-native-LP64-le-v1.10.3")

    def inspect_engine(self, **kwargs):
        if kwargs != {"required_greedy_frontier": True}:
            raise AssertionError("The explicit frontier protocol must be checked")

    def run_frontier(self, *, index, requests, response, log_prefix):
        fields = requests.read_text(encoding="ascii").strip().split("\t")
        kind, key, sequence = fields[:3]
        part = index.stem
        self.calls.append((part, kind, sequence))
        rows = []
        if kind == "N":
            rows.append(f"N\t{key}\n")
        elif kind == "V":
            score, length, db_length, threshold = map(float, fields[2:])
            bitscore = (0.3176 * score - (-2.009915479)) / 0.6931471805
            evalue = db_length * length * math.pow(2, -bitscore)
            rows.append(f"V\t{key}\t{bitscore:.17g}\t{evalue:.17g}\t{'reject' if self.reject or evalue > threshold else 'accept'}\n")
        else:
            endpoints = range(len(sequence) - 1, -1, -1) if kind == "A" else [len(sequence) - 1]
            for endpoint in endpoints:
                lengths = range(endpoint + 1, 0, -1) if kind == "A" else ([len(sequence)] if kind == "B" else range(len(sequence), int(fields[3]) - 1, -1))
                occurrences, longest = [], 1 if kind == "A" else 0
                for length in lengths:
                    query = sequence[endpoint - length + 1:endpoint + 1]
                    occurrences = [(protein[position:], local, position, token) for local, (token, protein) in enumerate(self.records[part])
                                   for position in range(len(protein)) if protein.startswith(query, position)]
                    if occurrences:
                        longest = length
                        break
                occurrences.sort()
                rows.append(f"E\t{key}\t{endpoint}\t{endpoint - longest + 1}\t{longest}\t0\t{len(occurrences)}\n")
                for _, local, position, token in occurrences:
                    rows.append(f"S\t{key}\t{endpoint}\t{local}\t{position}\t{token}\n")
        rows.append(f"Z\t{key}\n")
        text = "".join(rows)
        if self.corrupt is not None:
            text = self.corrupt(kind, part, text)
        response.write_text(text, encoding="ascii")


class GreedyReplayTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.counter = 0

    def path(self, name):
        self.counter += 1
        return self.root / (str(self.counter) + name)

    def reference(self, records):
        grouped, ledger, fastas, indexes = {}, [], {}, {}
        for ordinal, (part, token, sequence) in enumerate(records, 1):
            local = len(grouped.setdefault(part, []))
            grouped[part].append((token, sequence))
            raw = f">{token}\n{sequence}\n".encode("ascii")
            ledger.append(dict(ordinal=ordinal, local_ordinal=local, part_id=part, header=token,
                               taxid=int(token.rsplit("_", 1)[1]), residues=len(sequence),
                               record_sha256=hashlib.sha256(raw).hexdigest()))
        for part, values in grouped.items():
            path = self.path(part + ".faa")
            path.write_text("".join(f">{token}\n{sequence}\n" for token, sequence in values), encoding="ascii", newline="\n")
            fastas[part] = path
            indexes[part] = self.root / (part + ".fmi")
            indexes[part].write_bytes(struct.pack("<qii", sum(len(sequence) for _, sequence in values) + len(values),
                                                  len(values), 22) + OWN_LETTERS)
        ledger_path, taxonomy = self.path("records.jsonl"), self.path("nodes.dmp")
        ledger_path.write_text("".join(json.dumps(row) + "\n" for row in ledger), encoding="ascii")
        taxids = {row["taxid"] for row in ledger}
        taxonomy.write_text("1\t|\t1\t|\n100\t|\t1\t|\n200\t|\t1\t|\n" +
                            "".join(f"{taxid}\t|\t{100 if taxid < 200 else 200}\t|\n" for taxid in sorted(taxids)), encoding="ascii")
        reference = prepare_reference(fastas, ledger_path, taxonomy, self.path("reference"))
        return reference, indexes, grouped

    def prepare(self, reference, objects, *, profile=None, limits=greedy.GreedyLimits(), change=None):
        profile = profile or KaijuProfile(mode="greedy", mismatches=0)
        rows = []
        for object_id, fragments in objects:
            if fragments is not None:
                rows.append(f"Q\t{object_id}\t100\n")
                for aa in ALPHABET:
                    rows.append(f"D\t{object_id}\t{aa}\t5\n")
                    rows.append(f"B\t{object_id}\t{aa}" + "".join(f"\t{other}:-1" for other in ALPHABET if other != aa) + "\n")
                for ordinal, fragment in enumerate(fragments):
                    sequence, masks = fragment if isinstance(fragment, tuple) else (fragment, [])
                    rows.append(f"F\t{object_id}\t{ordinal}\t{len(sequence) * 5}\t{sequence}\n")
                    for left, right in masks:
                        rows.append(f"M\t{object_id}\t{ordinal}\t{left}\t{right}\n")
            rows.append(f"U\t{object_id}\t0\n")
        path = self.path("prepared.tsv")
        text = "".join(rows)
        path.write_text(change(text) if change is not None else text, encoding="ascii")
        prepared = greedy.prepare_greedy(path, (key for key, _ in objects), self.path("prepared.sqlite"), profile, reference, limits=limits)
        return prepared, path

    def run_replay(self, reference, indexes, prepared, adapter):
        output, latent, coverage, state = (self.path(name) for name in ("final.tsv", "latent.jsonl", "coverage.jsonl", "runtime.sqlite"))
        summary = greedy.run_greedy_parts(prepared, reference, indexes, adapter, output, state,
                                          latent_output=latent, coverage_output=coverage)
        return summary, {r.object_id: r.fields() for r in parse_results(output)}, [json.loads(s) for s in latent.read_text().splitlines()], [json.loads(s) for s in coverage.read_text().splitlines()], state

    def test_equal_taxa_all_parts_short_objects_and_part_order(self):
        query = ALPHABET
        reference, indexes, records = self.reference([("a", "p_110", query), ("b", "q_210", query)])
        prepared, _ = self.prepare(reference, [("x", [query]), ("short", None)])
        for parts in (indexes, dict(reversed(list(indexes.items())))):
            adapter = FakeAdapter(records)
            summary, answers, latent, coverage, _ = self.run_replay(reference, parts, prepared, adapter)
            self.assertEqual(answers, {"x": ("C", 1, 100), "short": ("U", 0, 0)})
            self.assertEqual((summary.objects, summary.classified, summary.parts), (2, 1, 2))
            self.assertEqual(summary.part_request_count, summary.request_count * 2)
            self.assertEqual(latent[0]["latent_score"], 100)
            self.assertIsNone(latent[1]["query_length"])
            self.assertEqual([row["part_requests"] for row in coverage], [6, 2])
            self.assertTrue(all(set(row["parts"]) == {"a", "b"} for row in coverage))

    def test_duplicate_headers_keep_distinct_ordinals(self):
        reference, indexes, records = self.reference([("a", "repeat_110", ALPHABET), ("a", "repeat_110", ALPHABET), ("b", "repeat_110", ALPHABET)])
        prepared, _ = self.prepare(reference, [("x", [ALPHABET])])
        _, answers, _, _, state = self.run_replay(reference, indexes, prepared, FakeAdapter(records))
        self.assertEqual(answers["x"], ("C", 110, 100))
        with closing(sqlite3.connect(state)) as db:
            self.assertEqual(db.execute("SELECT count(DISTINCT record) FROM occurrences").fetchone()[0], 3)

    def test_source_taxid_cap21_uses_global_suffix_order(self):
        records = [("a" if i % 2 else "b", f"p_{110+i}", ALPHABET) for i in range(21)] + [("a", "outlier_210", ALPHABET)]
        reference, indexes, grouped = self.reference(records)
        prepared, _ = self.prepare(reference, [("x", [ALPHABET])])
        _, answers, _, _, _ = self.run_replay(reference, indexes, prepared, FakeAdapter(grouped))
        self.assertEqual(answers["x"], ("C", 100, 100))

    def test_source_interval_cap20_and_equal_priority_insertion_order(self):
        fragments = ["ACDEF" + ALPHABET[i // 20] + ALPHABET[i % 20] for i in range(21)]
        records = [("a" if i % 2 else "b", f"p_{110+i}" if i < 20 else "outlier_210", fragment) for i, fragment in enumerate(fragments)]
        reference, indexes, grouped = self.reference(records)
        profile = KaijuProfile(mode="greedy", min_length=7, min_score=10, mismatches=0, max_evalue=1e20)
        prepared, _ = self.prepare(reference, [("x", fragments)], profile=profile)
        _, answers, latent, _, state = self.run_replay(reference, indexes, prepared, FakeAdapter(grouped))
        self.assertEqual(answers["x"], ("C", 100, 35))
        self.assertEqual(latent[0]["interval_count"], 20)
        with closing(sqlite3.connect(state)) as db:
            seqs = [json.loads(row[0])["seq"] for row in db.execute("SELECT payload FROM trace WHERE event='search' ORDER BY ordering")]
            self.assertEqual(seqs, fragments)

    def test_native_evalue_rejection_keeps_hidden_best_score(self):
        reference, indexes, records = self.reference([("a", "p_110", ALPHABET)])
        prepared, _ = self.prepare(reference, [("x", [ALPHABET])])
        _, answers, latent, _, _ = self.run_replay(reference, indexes, prepared, FakeAdapter(records, reject=True))
        self.assertEqual(answers["x"], ("U", 0, 0))
        self.assertEqual(latent[0]["latent_score"], 100)
        self.assertGreater(latent[0]["evalue"], 0)

    def test_lazy_seg_strict_length_boundary(self):
        query = ALPHABET[:12] + "AAAAAA" + ALPHABET[:11]
        reference, indexes, records = self.reference([("a", "p_110", ALPHABET[:12]), ("b", "q_210", ALPHABET[:11])])
        profile = KaijuProfile(mode="greedy", min_length=11, min_score=10, mismatches=0, max_evalue=1e20)
        prepared, _ = self.prepare(reference, [("x", [(query, [(12, 17)])])], profile=profile)
        _, answers, _, _, state = self.run_replay(reference, indexes, prepared, FakeAdapter(records))
        self.assertEqual(answers["x"], ("C", 110, 60))
        with closing(sqlite3.connect(state)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM trace WHERE event='search'").fetchone()[0], 1)

    def test_overlapping_seg_regions_equal_the_merged_region(self):
        # SEG hands back a pair that shares residues about once in a few million
        # fragments ([133,155] [155,165] in its own code). Kaiju keeps the pair and
        # drops the piece between them, because that piece's length underflows
        # size_t and its score comes out 0, so the pair must give exactly what the
        # one region covering both gives. It is no reason to refuse the job.
        query = ALPHABET[:12] + "AAAAAAAAA" + ALPHABET[:12]
        profile = KaijuProfile(mode="greedy", min_length=11, min_score=10, mismatches=0, max_evalue=1e20)
        seen = []
        for masks in ([(12, 17), (17, 20)], [(12, 20)]):
            reference, indexes, records = self.reference([("a", "p_110", ALPHABET[:12]),
                                                          ("b", "q_210", ALPHABET[:11])])
            prepared, _ = self.prepare(reference, [("x", [(query, masks)])], profile=profile)
            with closing(sqlite3.connect(prepared.path)) as db:
                self.assertEqual(db.execute("SELECT left_pos,right_pos FROM masks ORDER BY ordering").fetchall(),
                                 [tuple(region) for region in masks])
            _, answers, _, _, _ = self.run_replay(reference, indexes, prepared, FakeAdapter(records))
            seen.append(answers["x"])
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(seen[0], ("C", 110, 60))

    def test_seg_regions_outside_the_fragment_or_not_rising_are_refused(self):
        query = ALPHABET[:12] + "AAAAAAAAA" + ALPHABET[:12]
        profile = KaijuProfile(mode="greedy", min_length=11, min_score=10, mismatches=0, max_evalue=1e20)
        for masks in ([(12, len(query))],        # right outside the fragment
                      [(12, 20), (13, 19)],      # the right end does not rise
                      [(12, 20), (12, 25)],      # the left end does not rise
                      [(20, 12)]):               # left after right
            reference, _, _ = self.reference([("a", "p_110", ALPHABET[:12])])
            with self.assertRaisesRegex(greedy.GreedyReplayError, "SEG"):
                self.prepare(reference, [("x", [(query, masks)])], profile=profile)

    def test_a_pinned_chunk_input_stands_in_for_its_preparation(self):
        # Greedy by levels holds a chunk until its last pass ends. Its prepared SQLite and
        # Kaiju's preparation would be 75 % of the job's peak on disk, so the input that
        # mpgreedy reads is pinned when it is written, and the preparation goes.
        from metapool.results.greedy_native import NativeCoordinator, NativeInput
        reference, _, _ = self.reference([("a", "p_110", ALPHABET), ("b", "q_210", ALPHABET)])
        prepared, source = self.prepare(reference, [("x", [ALPHABET, ALPHABET[:12]]), ("short", None),
                                                    ("y", [(ALPHABET[:12] + "AAAAAAAAA" + ALPHABET[:12],
                                                            [(12, 17), (17, 20)])])],
                                         profile=KaijuProfile(mode="greedy", min_length=11, min_score=10,
                                                              mismatches=0, max_evalue=1e20))
        written = self.path("levels-input.tsv")
        pinned = NativeCoordinator.write_input(prepared, written, reference)
        self.assertIsInstance(pinned, NativeInput)
        self.assertEqual(pinned.sha256, hashlib.sha256(written.read_bytes()).hexdigest())
        self.assertEqual((pinned.profile, pinned.objects, pinned.limits, pinned.reference_sha256),
                         (prepared.profile, prepared.objects, prepared.limits, prepared.reference_sha256))

        # the very bytes, and the very object list, the final replay used to rebuild
        again = self.path("native-input.tsv")
        expected = NativeCoordinator._write_input(prepared, again, lambda: None)
        self.assertEqual(written.read_bytes(), again.read_bytes())
        self.assertEqual(pinned.object_list(), expected)
        self.assertIn((2, "short", None), pinned.object_list())

        # it no longer needs what it was made from
        prepared.path.unlink()
        source.unlink()
        pinned.verify(reference)
        self.assertEqual(pinned.object_list(), expected)

        # and it refuses what it was not written as
        other = SimpleNamespace(sha256="0" * 64)
        with self.assertRaisesRegex(greedy.GreedyReplayError, "input/reference changed"):
            pinned.verify(other)
        with written.open("ab") as stream:
            stream.write(b"\n")
        with self.assertRaisesRegex(greedy.GreedyReplayError, "input/reference changed"):
            pinned.verify(reference)

    def test_the_pinned_input_does_not_launder_a_changed_preparation_or_reference(self):
        # the preparation is deleted once its input is written, so
        # a SQLite changed after validation must be refused before it becomes trusted
        # bytes, and the pack's own files must still be checked, not only its manifest pin.
        from metapool.results.greedy_native import NativeCoordinator
        from metapool.results.mem_replay import MemReplayError
        reference, _, _ = self.reference([("a", "p_110", ALPHABET)])
        prepared, _ = self.prepare(reference, [("x", [ALPHABET])])
        with closing(sqlite3.connect(prepared.path)) as db:
            db.execute("UPDATE fragments SET score = score")      # rewrites the file, same rows
            db.execute("INSERT INTO metadata VALUES ('touched', '1')")
            db.commit()
        with self.assertRaisesRegex(greedy.GreedyReplayError, "preparation/reference changed"):
            NativeCoordinator.write_input(prepared, self.path("levels-input.tsv"), reference)

        reference, _, _ = self.reference([("a", "p_110", ALPHABET)])
        prepared, _ = self.prepare(reference, [("x", [ALPHABET])])
        pinned = NativeCoordinator.write_input(prepared, self.path("levels-input.tsv"), reference)
        pinned.verify(reference)
        # one byte of a pack file, its size unchanged
        pack_file = max((path for path in reference.folder.iterdir()
                         if path.is_file() and path.suffix not in {".json"}), key=lambda path: path.stat().st_size)
        data = bytearray(pack_file.read_bytes())
        data[len(data) // 2] ^= 0x01
        pack_file.write_bytes(bytes(data))
        with self.assertRaises((MemReplayError, greedy.GreedyReplayError)):
            pinned.verify(reference)

    def test_score_sets_carry_each_distinct_table_once(self):
        # the score tables were 2.2 KB of each object's 3.3 KB of chunk input, which
        # Greedy by levels holds for the whole job, and they are the same for every object
        # of one profile. Interning must follow the exact ordered contents — tables
        # that differ must stay different sets, never be assumed one table.
        from metapool.results import greedy_levels
        from metapool.results.greedy_native import NativeCoordinator
        reference, _, _ = self.reference([("a", "p_110", ALPHABET)])
        profile = KaijuProfile(mode="greedy", min_length=11, min_score=10, mismatches=0, max_evalue=1e20)
        objects = [("x", [ALPHABET]), ("y", [ALPHABET[:12]]), ("z", [ALPHABET[:12]]), ("short", None)]
        # y's W differs from everyone else's; its fragment has no W, so its scores still hold
        prepared, _ = self.prepare(reference, objects, profile=profile,
                                   change=lambda text: text.replace("D\ty\tW\t5\n", "D\ty\tW\t7\n"))
        own, shared = self.path("own.tsv"), self.path("shared.tsv")
        NativeCoordinator._write_input(prepared, own, lambda: None)
        NativeCoordinator._write_input(prepared, shared, lambda: None, shared_tables=True)
        rows = shared.read_text(encoding="ascii").splitlines()
        self.assertEqual(sum(row.startswith("TD\t") for row in rows), 2)
        self.assertEqual(sum(row.startswith("TS\t") for row in rows), 40)
        self.assertEqual([row for row in rows if row.startswith("T\t")], ["T\tx\t0", "T\ty\t1", "T\tz\t0"])
        self.assertFalse(any(row.startswith(("D\t", "S\t")) for row in rows))
        # every set is defined before the first object that names it
        first_use = {row.split("\t")[2]: number for number, row in enumerate(rows) if row.startswith("T\t")}
        for number, row in enumerate(rows):
            if row.startswith(("TD\t", "TS\t")):
                self.assertLess(number, first_use[row.split("\t")[1]])
        # the Python reader (the reference for mpgreedy's planner) sees what the old form says
        self.assertEqual(greedy_levels.read_chunk(shared), greedy_levels.read_chunk(own))
        self.assertLess(shared.stat().st_size, own.stat().st_size)
        # and refuses an object naming a set that was never written
        broken = self.path("broken.tsv")
        broken.write_text(shared.read_text(encoding="ascii").replace("T\tz\t0\n", "T\tz\t9\n"), encoding="ascii")
        with self.assertRaises(greedy_levels.GreedyLevelsError):
            greedy_levels.read_chunk(broken)

    def test_missing_ack_endpoint_or_completion_prevents_publication(self):
        reference, indexes, records = self.reference([("a", "p_110", ALPHABET), ("b", "q_210", ALPHABET)])
        prepared, _ = self.prepare(reference, [("x", [ALPHABET])])
        def remove_ack(kind, part, text):
            return "".join(line for line in text.splitlines(True) if not (kind == "N" and part == "b" and line.startswith("N\t")))
        def remove_z(kind, part, text):
            return "".join(line for line in text.splitlines(True) if not (kind == "A" and part == "b" and line.startswith("Z\t")))
        def remove_endpoint(kind, part, text):
            return "".join(line for line in text.splitlines(True) if not (kind == "A" and part == "b" and line.startswith(("E\tq00000001\t0\t", "S\tq00000001\t0\t"))))
        for corruption in (remove_ack, remove_z, remove_endpoint):
            target = self.path("failed.tsv")
            with self.assertRaises(greedy.GreedyReplayError):
                greedy.run_greedy_parts(prepared, reference, indexes, FakeAdapter(records, corrupt=corruption), target, self.path("failed.sqlite"))
            self.assertFalse(target.exists())

    def test_mutated_native_preparation_is_rejected(self):
        reference, indexes, records = self.reference([("a", "p_110", ALPHABET)])
        prepared, raw = self.prepare(reference, [("x", [ALPHABET])])
        raw.write_bytes(raw.read_bytes() + b"\n")
        target = self.path("failed.tsv")
        with self.assertRaisesRegex(greedy.GreedyReplayError, "preparation changed"):
            greedy.run_greedy_parts(prepared, reference, indexes, FakeAdapter(records), target, self.path("failed.sqlite"))
        self.assertFalse(target.exists())

    def test_limits_and_cancellation_refuse_without_partial_result(self):
        reference, indexes, records = self.reference([("a", "p_110", ALPHABET), ("b", "q_210", ALPHABET)])
        for limits in (greedy.GreedyLimits(max_rounds=1), greedy.GreedyLimits(max_response_bytes=1), greedy.GreedyLimits(max_protocol_bytes=1)):
            prepared, _ = self.prepare(reference, [("x", [ALPHABET])], limits=limits)
            target = self.path("failed.tsv")
            with self.assertRaises(greedy.GreedyReplayError):
                greedy.run_greedy_parts(prepared, reference, indexes, FakeAdapter(records), target, self.path("failed.sqlite"))
            self.assertFalse(target.exists())
        prepared, _ = self.prepare(reference, [("x", [ALPHABET])])
        def cancel():
            raise RuntimeError("requested cancellation")
        with self.assertRaisesRegex(RuntimeError, "requested cancellation"):
            greedy.run_greedy_parts(prepared, reference, indexes, FakeAdapter(records), self.path("cancelled.tsv"), self.path("cancelled.sqlite"), check_cancelled=cancel)

    def test_default_limits_hold_real_metagenome_chunks(self):
        # real 2x250 honey-bee reads needed up to 0.87 M requests and 55,000 candidates per
        # chunk of 256 pairs on a 275,000-protein database, and one chunk passed the old 1 M bound
        limits = greedy.GreedyLimits()
        self.assertGreaterEqual(limits.max_rounds, 16 * 1_000_000)
        self.assertGreaterEqual(limits.max_candidates, 16 * 2_000_000)
        self.assertGreaterEqual(limits.max_match_nodes, 16 * 4_000_000)
        # mpgreedy numbers its rounds with a C++ int
        greedy.GreedyLimits(max_rounds=2**31 - 1)
        with self.assertRaisesRegex(ValueError, "C\\+\\+ int"):
            greedy.GreedyLimits(max_rounds=2**31)

    def test_preparation_missing_terminal_and_bad_substitutions_are_rejected(self):
        reference, _, _ = self.reference([("a", "p_110", ALPHABET)])
        for change in (lambda text: text.replace("U\tx\t0\n", ""),
                       lambda text: text.replace("\tC:-1", "\tC:-999", 1),
                       lambda text: text.replace("F\tx\t0\t100", "F\tx\t0\t101")):
            with self.assertRaises(greedy.GreedyReplayError):
                self.prepare(reference, [("x", [ALPHABET])], change=change)

    def test_cancellation_after_first_partial_search_does_not_publish(self):
        reference, indexes, records = self.reference([("a", "p_110", ALPHABET), ("b", "q_210", ALPHABET)])
        prepared, _ = self.prepare(reference, [("x", [ALPHABET])])
        cancelled = False
        class CancellingAdapter(FakeAdapter):
            def run_frontier(self, **kwargs):
                nonlocal cancelled
                super().run_frontier(**kwargs)
                if self.calls[-1][:2] == ("a", "A"):
                    cancelled = True
        def check():
            if cancelled:
                raise RuntimeError("requested mid-search cancellation")
        output, state = self.path("cancelled.tsv"), self.path("cancelled.sqlite")
        with self.assertRaisesRegex(RuntimeError, "mid-search cancellation"):
            greedy.run_greedy_parts(prepared, reference, indexes, CancellingAdapter(records), output, state, check_cancelled=check)
        self.assertFalse(output.exists())
        with closing(sqlite3.connect(state)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM part_answers").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM answers").fetchone()[0], 0)

    def test_old_response_mutation_in_later_round_is_not_repinned(self):
        reference, indexes, records = self.reference([("a", "p_110", ALPHABET)])
        prepared, _ = self.prepare(reference, [("x", [ALPHABET])])
        class MutatingAdapter(FakeAdapter):
            def run_frontier(self, **kwargs):
                super().run_frontier(**kwargs)
                if self.calls[-1][1] == "V":
                    old = kwargs["response"].parent / "00000001.a.response.tsv"
                    old.write_bytes(old.read_bytes() + b"changed after ingestion\n")
        output = self.path("failed.tsv")
        with self.assertRaisesRegex(greedy.GreedyReplayError, "protocol file changed"):
            greedy.run_greedy_parts(prepared, reference, indexes, MutatingAdapter(records), output, self.path("failed.sqlite"))
        self.assertFalse(output.exists())


class NativeCoordinatorStartTests(unittest.TestCase):
    def test_a_failed_index_check_stops_the_session_it_opened(self):
        """The caller never gets a coordinator whose constructor failed, so
        the constructor stops the session it opened when the index check after it fails."""
        from unittest import mock
        from metapool.results import greedy_native
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            index = base / "part.fmi"
            index.write_bytes(b"index")
            aborted = []
            session = SimpleNamespace(abort=aborted.append)
            runner = SimpleNamespace(open_session=lambda argv, **options: session)
            engine = SimpleNamespace(root=base, executable=lambda name: base / name)
            adapter = SimpleNamespace(runner=runner, engine=engine)
            reference = SimpleNamespace(parts=["p1"], folder=base, total_residues=5, part_counts=lambda part: (1, 5),
                                        limits=SimpleNamespace(max_taxonomy_depth=64))
            changed = greedy_native.GreedyReplayError("Pinned Greedy index changed")
            with mock.patch.object(greedy_native, "native_supported", lambda adapter: True), \
                    mock.patch.object(greedy_native.NativeCoordinator, "check_indexes", side_effect=changed):
                with self.assertRaisesRegex(greedy_native.GreedyReplayError, "index changed"):
                    greedy_native.NativeCoordinator("mpgreedy", adapter, reference, {"p1": index}, base / "nodes.dmp",
                                                    KaijuProfile(mode="greedy"), base / "logs")
            self.assertEqual(aborted, [changed])


if __name__ == "__main__":
    unittest.main()
