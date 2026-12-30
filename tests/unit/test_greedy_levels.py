"""Greedy by levels: planning functions (equality with the monolith is checked in WSL)."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from metapool.results import greedy_levels as gl

PROFILE = {"min_length": 11, "min_score": 65, "mismatches": 3}


def obj(fragments, subs=None):
    diag = {aa: 5 for aa in gl.AMINO}
    return {"id": "mp000000000001", "query_length": "100", "diag": diag,
            "subs": subs or {aa: [(b, -1) for b in gl.AMINO if b != aa][:3] for aa in gl.AMINO},
            "fragments": fragments}


class SeedTests(unittest.TestCase):
    def test_seeds_follow_mpgreedy_discovery(self):
        # endpoint 19: match of 12 (start 8); 18: 12 (start 7 < 8: new); 17: 5 (too short)
        lengths = [1] * 20
        lengths[19], lengths[18], lengths[17] = 12, 12, 5
        lengths[16] = 16  # start 1: recorded, then stop (start <= 1)
        self.assertEqual(gl._seeds(lengths), [(19, 8, 12), (18, 7, 12), (16, 1, 16)])

    def test_chain_visits_the_samelen_group_and_stops(self):
        nodes = [(19, 8, 12), (18, 7, 12), (16, 1, 16), (10, 2, 9)]
        # longest group (16) has one node -> next group (12): head, then later members; then stop
        self.assertEqual(gl._chain(nodes), [(16, 1, 16), (19, 8, 12), (18, 7, 12)])
        self.assertEqual(gl._chain([(9, 1, 9), (5, 0, 6)]), [(9, 1, 9), (5, 0, 6)])


class LevelTests(unittest.TestCase):
    def test_level0_cuts_seg_pieces_like_mpgreedy(self):
        o = obj([{"score": 150, "seq": "A" * 30, "masks": [(13, 15)]}])
        pieces = gl._level0(o, PROFILE)
        self.assertEqual([len(p) for p, _ in pieces], [13, 14])  # [0,13) and [16,30); both > 11 and >= 65
        o = obj([{"score": 150, "seq": "A" * 30, "masks": [(12, 15)]}])
        self.assertEqual([len(p) for p, _ in gl._level0(o, PROFILE)], [14])  # 12 x 5 = 60 < 65: dropped
        o = obj([{"score": 150, "seq": "A" * 30, "masks": []}])
        self.assertEqual(gl._level0(o, PROFILE), [("A" * 30, 150)])
        # SEG regions may share residues, and Kaiju drops the piece between
        # them, so a pair reads exactly like the one region that covers both.
        overlapping = obj([{"score": 150, "seq": "A" * 30, "masks": [(13, 15), (15, 16)]}])
        merged = obj([{"score": 150, "seq": "A" * 30, "masks": [(13, 16)]}])
        self.assertEqual([len(p) for p, _ in gl._level0(overlapping, PROFILE)], [13, 13])
        self.assertEqual(gl._level0(overlapping, PROFILE), gl._level0(merged, PROFILE))

    def test_every_admitted_region_list_cuts_as_kaiju_does(self):
        """Exhaustive equality with Kaiju's own loop, for every region list the
        preparation now admits on a short fragment.

        Kaiju cuts the pieces in ConsumerThread.cpp getNextFragment():
            size_t length = curr_loc->ssr->left - start;
            if(length > config->min_fragment_length) {
                score = calcScore(f->seq, start, length, 0);     // i from start to start+length
                if(score >= config->min_score) keep f->seq.substr(start, length);
            }
            start = curr_loc->ssr->right + 1;
        and the same once more for the tail. _kaiju_pieces below is that, with the
        size_t arithmetic kept exact, so an overlap underflows here as it does there.
        """
        mask64, residues = (1 << 64) - 1, 14
        sequence = "".join(gl.AMINO[i % len(gl.AMINO)] for i in range(residues))
        profile = {"min_length": 2, "min_score": 1, "mismatches": 0}

        def _kaiju_pieces(masks):
            kept, start = [], 0
            for left, right in list(masks) + [(residues, None)]:
                length = (left - start) & mask64
                if length > profile["min_length"]:
                    stop = (start + length) & mask64          # calcScore's bound, wrapping
                    score = stop - start if stop > start else 0   # diagonal is 1 per residue
                    if score >= profile["min_score"]:
                        kept.append(sequence[start:stop])
                if right is not None:
                    start = right + 1
            return kept

        # every list of one, two or three regions prepare_greedy now admits:
        # inside the fragment, and both ends strictly rising.
        single = [(left, right) for left in range(residues) for right in range(left, residues)]
        lists = [[one] for one in single]
        for one in single:
            for two in single:
                if two[0] > one[0] and two[1] > one[1]:
                    lists.append([one, two])
                    for three in single:
                        if three[0] > two[0] and three[1] > two[1]:
                            lists.append([one, two, three])
        self.assertGreater(len(lists), 2000)

        one_per_residue = {aa: 1 for aa in gl.AMINO}
        overlapping = 0
        for masks in lists:
            overlapping += any(b[0] <= a[1] for a, b in zip(masks, masks[1:]))
            fragment = {"score": residues, "seq": sequence, "masks": masks}
            o = dict(obj([fragment]), diag=one_per_residue)
            self.assertEqual([piece for piece, _ in gl._level0(o, profile)], _kaiju_pieces(masks),
                             f"masks {masks}")
        self.assertGreater(overlapping, 100)   # the case this test exists for is in there

    def test_children_stop_below_the_floor(self):
        o = obj([], subs={aa: [("C", 4), ("D", -2), ("E", -9)] for aa in gl.AMINO})
        candidate = {"seq": "A" * 20, "priority": 100, "num_mm": 0, "diff": 0}
        nodes = [(19, 8, 12)]
        # prefix score 100, minus diag 5 -> 95; +4 = 99, -2 = 93, -9 = 86
        self.assertEqual([c["priority"] for c in gl._children(o, candidate, nodes, 90, PROFILE)], [99, 93])
        self.assertEqual([c["priority"] for c in gl._children(o, candidate, nodes, 0, PROFILE)], [99, 93, 86])
        child = gl._children(o, candidate, nodes, 0, PROFILE)[0]
        self.assertEqual((child["b_key"], child["t_key"], child["num_mm"]),
                         ("B\tC" + "A" * 12, "T\t" + "A" * 7 + "C" + "A" * 12 + "\t13", 1))

    def test_plan_stages_use_the_earlier_folds(self):
        o = obj([{"score": 100, "seq": "A" * 20, "masks": []}],
                subs={aa: [("C", 4)] for aa in gl.AMINO})
        keys, floors = gl.plan_chunk([o], PROFILE, {}, "A")
        self.assertEqual(keys, ["A\t" + "A" * 20])
        lengths = [1] * 20
        lengths[19] = 12  # exact match of 12 -> b0 = 60 < min score 65 -> floor 0
        values = {"A\t" + "A" * 20: lengths}
        b_keys, floors = gl.plan_chunk([o], PROFILE, values, "1B")
        self.assertEqual((b_keys, floors), (["B\tC" + "A" * 12], {o["id"]: 0}))
        values["B\tC" + "A" * 12] = False
        self.assertEqual(gl.plan_chunk([o], PROFILE, values, "1T")[0], [])  # no part has the variant
        values["B\tC" + "A" * 12] = True
        self.assertEqual(gl.plan_chunk([o], PROFILE, values, "1T")[0], ["T\t" + "A" * 7 + "C" + "A" * 12 + "\t13"])
        self.assertEqual(gl.plan_chunk([o], PROFILE, values, "F"), ([], {o["id"]: 0}))
        self.assertEqual(gl.stages(3), ["A", "1B", "1T", "2B", "2T", "3B", "3T"])


class FileTests(unittest.TestCase):
    def test_cursor_reads_each_chunk_block_once(self):
        folder = Path(tempfile.mkdtemp())
        (folder / "x.requests").write_text("c1\tA\tAAA\nc1\tB\tC\nc2\tT\tAAA\t2\nc3\tB\tD\n")
        (folder / "x.fold").write_text("1,2,3\n1\n2\n0\n")
        cursor = gl._Cursor(folder / "x.requests", folder / "x.fold")
        self.assertEqual(cursor.block("c1"), {"A\tAAA": [1, 2, 3], "B\tC": True})
        self.assertEqual(cursor.block("c3"), {"B\tD": False})  # c2 skipped, not lost order
        cursor.close()

    def test_a_fold_cut_short_is_an_error_not_a_no(self):
        # the answer missing after the cut read as "" and a B row of the old form took it for "0":
        # the candidate was gone from every later pass. mpgreedy refuses it; so does this mirror now
        for requests, fold in (("c1\tB\tC\nc1\tB\tD\n", "1\n"), ("c1\tb\tCD\tAAA\nc1\tb\tEF\tAAA\n", "10\n"),
                               ("c1\tB\tC\n", "2\n"), ("c1\tT\tAAA\t2\n", "")):
            folder = Path(tempfile.mkdtemp())
            (folder / "x.requests").write_text(requests)
            (folder / "x.fold").write_text(fold)
            cursor = gl._Cursor(folder / "x.requests", folder / "x.fold")
            with self.subTest(fold=fold), self.assertRaises(gl.GreedyLevelsError):
                cursor.block("c1")
            cursor.close()

    def test_compact_rows_stand_for_exactly_the_old_rows(self):
        # the substitutions of one candidate differ only in their first letter; on a real
        # database they were ~56 of ~75 KB per read pair. Consecutive B keys with the same rest
        # of the word are one row; expanded in order it gives back every key once, in order.
        keys = ["B\tCAAA", "B\tDAAA", "B\tCAAA", "B\tEAAA", "B\tCKKK", "B\tDKKK", "B\tDAAA", "B\tFAAA",
                "T\tAAAA\t3", "B\tGAAA"]
        rows = gl.compact_rows(keys)
        self.assertEqual(rows, ["b\tCDE\tAAA", "b\tCD\tKKK", "b\tF\tAAA", "T\tAAAA\t3", "b\tG\tAAA"])
        expanded = []
        for row in rows:
            expanded += list(gl.expand_b_row(row, "0" * len(row.split("\t")[1]))) if row[0] == "b" else [row]
        self.assertEqual(expanded, list(dict.fromkeys(keys)))

    def test_a_compact_row_is_read_back_and_a_damaged_one_refused(self):
        folder = Path(tempfile.mkdtemp())
        (folder / "x.requests").write_text("c1\tb\tCDE\tAAA\nc1\tB\tFAAA\nc2\tb\tC\tKKK\n")
        (folder / "x.fold").write_text("101\n1\n0\n")
        cursor = gl._Cursor(folder / "x.requests", folder / "x.fold")
        self.assertEqual(cursor.block("c1"), {"B\tCAAA": True, "B\tDAAA": False, "B\tEAAA": True, "B\tFAAA": True})
        self.assertEqual(cursor.block("c2"), {"B\tCKKK": False})
        cursor.close()
        for row, bits in (("b\tCC\tAAA", "10"), ("b\tCD\tAAA", "1"), ("b\tCD\tAAA", "12"), ("b\t\tAAA", ""),
                          ("b\tcD\tAAA", "10"), ("b\tCD", "10"), ("B\tCD\tAAA", "10")):
            with self.assertRaises(gl.GreedyLevelsError, msg=row):
                gl.expand_b_row(row, bits)

    def test_a_b_stage_is_written_compact_and_the_next_stage_reads_it(self):
        # the Python mirror of mpgreedy plan (checked byte for byte in WSL, check_levels_groups)
        folder = Path(tempfile.mkdtemp())
        seq = "A" * 20
        chunk = folder / "chunk.tsv"
        chunk.write_text("O\t1\tmp000000000001\t100\n"
                         + "D\tmp000000000001\t" + "\t".join(["5"] * 20) + "\n"
                         + "".join(f"S\t{aa}\tx\tC:4\tD:3\tE:2\n" for aa in gl.AMINO)
                         + f"F\tx\t100\t{seq}\n")
        lengths = [1] * 19 + [12]                            # one seed: endpoint 19, start 8
        (folder / "A.requests").write_text(f"c1\tA\t{seq}\n")
        (folder / "A.fold").write_text(",".join(map(str, lengths)) + "\n")
        path, floors = gl.write_stage_requests([("c1", chunk)], PROFILE, folder, "1B", lambda: None)
        self.assertEqual(path.read_text(), "c1\tb\tCDE\t" + "A" * 12 + "\n")
        (folder / "1B.fold").write_text("101\n")            # C and E exist in some part, D in none
        path, _ = gl.write_stage_requests([("c1", chunk)], PROFILE, folder, "1T", lambda: None)
        self.assertEqual(path.read_text(), "".join(f"c1\tT\t{'A' * 7}{letter}{'A' * 12}\t13\n" for letter in "CE"))

    def test_chunk_ranges_planned_apart_join_to_the_whole_plan(self):
        """A chunk's rows need only its own rows of the earlier stages, so contiguous ranges of
        chunks planned apart and joined in order are the whole plan (mpgreedy plan in pieces)."""
        folder = Path(tempfile.mkdtemp())
        seq = "A" * 20
        names, chunks = ["c1", "c2", "c3"], []
        for number, name in enumerate(names, 1):
            chunk = folder / f"{name}.tsv"
            chunk.write_text(f"O\t1\tmp{number:012d}\t100\n" + f"D\tmp{number:012d}\t" + "\t".join(["5"] * 20)
                             + "\n" + "".join(f"S\t{aa}\tx\tC:4\tD:3\tE:2\n" for aa in gl.AMINO)
                             + f"F\tx\t100\t{seq}\n")
            chunks.append((name, chunk))
        (folder / "A.requests").write_text("".join(f"{name}\tA\t{seq}\n" for name in names))
        (folder / "A.fold").write_text("".join(",".join(map(str, [1] * (20 - start) + [12] * start)) + "\n"
                                         for start in (1, 3, 8)))
        for stage in ("1B", "1T"):
            path, floors = gl.write_stage_requests(chunks, PROFILE, folder, stage, lambda: None)
            whole = path.read_text()
            joined, joined_floors = "", {}
            for first, last in ((0, 1), (1, 3)):
                path, piece_floors = gl.write_stage_requests(chunks[first:last], PROFILE, folder, stage, lambda: None)
                joined += path.read_text()
                joined_floors.update(piece_floors)
            self.assertEqual((joined, joined_floors), (whole, floors), stage)
            self.assertEqual({row.split("\t")[0] for row in whole.splitlines()}, set(names), stage)
            path.write_text(whole)  # the next stage reads the whole plan and a fold of it
            (folder / f"{stage}.fold").write_text("".join(
                ("10" * 13)[:len(row.split("\t")[2])] + "\n" if row.split("\t")[1] == "b" else "1\n"
                for row in whole.splitlines()))

    def test_listing_pages_follow_the_replay_page_sequence(self):
        folder = Path(tempfile.mkdtemp())
        requests = folder / "P1.requests"
        requests.write_text("c1\tL\tWORD\t0\t64\n")
        (folder / "P1.requests.p1").write_text("E\t3\t0\t4\t10\t310\x1eS\t3\t1\t0\tx\n")
        (folder / "P1.requests.p2").write_text("E\t3\t4\t0\t0\t0\n")
        self.assertEqual(gl.listing_pages(requests, ["p1", "p2"]),
                         ["c1\tL\tWORD\t64\t128", "c1\tL\tWORD\t192\t256"])
        # a first page above half the largest: the next pages are the largest (mpgreedy caps the
        # second page too; asked for 2 x 4,096, the replay would find no such page)
        (folder / "P1.requests.p1").write_text("E\t3\t0\t4\t10\t10010\x1eS\t3\t1\t0\tx\n")
        self.assertEqual(gl.listing_pages(requests, ["p1", "p2"], first_page=4096),
                         ["c1\tL\tWORD\t4096\t4096", "c1\tL\tWORD\t8192\t4096"])
        self.assertEqual(gl.listing_pages(requests, ["p1", "p2"], first_page=3000)[:2],
                         ["c1\tL\tWORD\t3000\t4096", "c1\tL\tWORD\t7096\t4096"])

    def test_levels_need_the_v2_coordinator(self):
        self.assertFalse(gl.levels_supported(None))
        self.assertFalse(gl.levels_supported(SimpleNamespace(root=Path("/t/mpgreedy-v1-linux-ubuntu24-v1"))))
        self.assertTrue(gl.levels_supported(SimpleNamespace(root=Path("/t/mpgreedy-v2-linux-ubuntu24-v1"))))
        self.assertTrue(gl.tables_shared(SimpleNamespace(root=Path("/t/mpgreedy-v7-linux-ubuntu24-v1"))))
        v8 = SimpleNamespace(root=Path("/t/mpgreedy-v8-linux-ubuntu24-v1"))
        self.assertTrue(gl.levels_supported(v8) and gl.tables_shared(v8))

    def test_the_part_pipeline_with_and_without_threads(self):
        """v3 keeps its command; v4 gets the part's share after the index, quoted."""
        import shlex
        args = ("/tools/mpgreedy", "/engine root/kaiju-frontier", "/engine root", "/db/a part.fmi",
                Path("/run/a requests"), Path("/run/a fold"))
        v3 = gl.part_pipeline(*args)
        v4 = gl.part_pipeline(*args, threads=8)
        self.assertEqual(v3[:4], ["/bin/bash", "-o", "pipefail", "-c"])
        self.assertEqual(v4[:4], v3[:4])
        session = "--session " + shlex.quote(args[3])
        self.assertIn(session + ") |", v3[4])
        self.assertEqual(v4[4], v3[4].replace(session + ")", session + " 8)"))
        self.assertIn("' 8) |", v4[4])
        for invalid in (0, -1, True, "8", 2.0):
            with self.subTest(threads=invalid), self.assertRaises(gl.GreedyLevelsError):
                gl.part_pipeline(*args, threads=invalid)
        # a computer with more threads than the worker takes: its limit, not a job that fails
        for many in (257, 384):
            self.assertEqual(gl.part_pipeline(*args, threads=many), gl.part_pipeline(*args, threads=256))

    def test_the_part_pipeline_with_a_prefetch(self):
        """v5 gets `--prefetch NEXT` after the share, quoted; without one the command is v4's."""
        import shlex
        args = ("/tools/mpgreedy", "/engine root/kaiju-frontier", "/engine root", "/db/a part.fmi",
                Path("/run/a requests"), Path("/run/a fold"))
        v4 = gl.part_pipeline(*args, threads=8)
        self.assertEqual(gl.part_pipeline(*args, threads=8, prefetch=None), v4)
        v5 = gl.part_pipeline(*args, threads=8, prefetch="/db/the next part.fmi")
        self.assertEqual(v5[4], v4[4].replace("' 8)", "' 8 --prefetch " + shlex.quote("/db/the next part.fmi") + ")"))
        frontier = shlex.split(v5[4].split("&& exec ")[1].split(") |")[0])
        self.assertEqual(frontier, ["/engine root/kaiju-frontier", "--session", "/db/a part.fmi", "8",
                                    "--prefetch", "/db/the next part.fmi"])
        for invalid in ("", "relative.fmi", "/db/a\0b.fmi", Path("/db/next.fmi"), 3):
            with self.subTest(prefetch=invalid), self.assertRaises(gl.GreedyLevelsError):
                gl.part_pipeline(*args, threads=8, prefetch=invalid)


if __name__ == "__main__":
    unittest.main()
