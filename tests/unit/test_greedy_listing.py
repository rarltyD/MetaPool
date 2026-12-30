"""Frontier v3: interval-only answers plus paged L listings give v1's results.

Synthetic workers only; the native v3 comparison against monolithic Kaiju is
the separate Linux harness (tests/runtime/run_linux_greedy_jobs.py).
"""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from metapool.results import greedy_replay as greedy
import test_greedy_replay as base
from test_greedy_replay import ALPHABET, FakeAdapter
from test_greedy_sessions import SessionAdapter


def listing_text(kind, fields, text):
    """v3 rows from the synthetic v1 rows: drop S for A/B/T; page them for L."""
    lines = text.splitlines(True)
    if kind != "L":
        return "".join(line for line in lines if not line.startswith("S\t"))
    skip, count = int(fields[3]), int(fields[4])
    suffixes = [line for line in lines if line.startswith("S\t")]
    return "".join([line for line in lines if line.startswith("E\t")] + suffixes[skip:skip + count]
                   + [line for line in lines if line.startswith("Z\t")])


class ListingMixin:
    frontier_listing = True

    def run_frontier(self, *, index, requests, response, log_prefix):
        fields = Path(requests).read_text(encoding="ascii").strip().split("\t")
        if fields[0] == "L":
            if len(fields) != 5:
                raise AssertionError("Malformed L request")
            # The exact whole-word search of B, then one page of its occurrences.
            Path(requests).with_suffix(".b").write_text("\t".join(["B"] + fields[1:3]) + "\n", encoding="ascii")
            requests = Path(requests).with_suffix(".b")
        super().run_frontier(index=index, requests=requests, response=response, log_prefix=log_prefix)
        if fields[0] == "L":
            Path(requests).unlink()
            self.calls[-1] = (self.calls[-1][0], "L", fields[2])
        text = listing_text(fields[0], fields, Path(response).read_text(encoding="ascii"))
        if self.listing_corrupt is not None:
            text = self.listing_corrupt(fields[0], index.stem, text)
        Path(response).write_text(text, encoding="ascii")


class ListingAdapter(ListingMixin, FakeAdapter):
    def __init__(self, records, *, page=None, listing_corrupt=None, **kwargs):
        super().__init__(records, **kwargs)
        self.listing_corrupt = listing_corrupt
        if page is not None:
            self.greedy_listing_page = page


class ListingSessionAdapter(ListingMixin, SessionAdapter):
    def __init__(self, records, *, page=None, **kwargs):
        super().__init__(records, **kwargs)
        self.listing_corrupt = None
        if page is not None:
            self.greedy_listing_page = page


class GreedyListingTests(unittest.TestCase):
    setUp, path, reference = base.GreedyReplayTests.setUp, base.GreedyReplayTests.path, base.GreedyReplayTests.reference
    prepare, run_replay = base.GreedyReplayTests.prepare, base.GreedyReplayTests.run_replay

    def many_taxa(self):
        # 30 taxa share the query word, spread over three parts in an order that
        # interleaves parts in global suffix order; the cap of 21 taxa applies.
        # The 5 taxa of the other genus (>=200) sort last globally but sit in
        # the first part: any merge other than global suffix order changes the LCA.
        records = []
        for number in range(30):
            high = number >= 25
            part = "a" if high else "bc"[number % 2]
            taxid = 210 + number if high else 110 + number
            tail = "Y" * (1 + number % 4) if high else ALPHABET[(number * 7) % 19] * (1 + number % 4)
            records.append((part, f"p{number}_{taxid}", ALPHABET[:12] + tail))
            if not high:
                records.append((part, f"d{number}_{taxid}", tail + ALPHABET[:12]))
        records.append(("a", "z_210", ALPHABET[4:]))
        return records

    def compare(self, records, objects, profile=None, pages=(1, 2, 3, 64)):
        reference, indexes, grouped = self.reference(records)
        prepared, _ = self.prepare(reference, objects, profile=profile)
        plain = FakeAdapter(grouped)
        expected = self.run_replay(reference, indexes, prepared, plain)
        summaries = []
        for page in pages:
            adapter = ListingAdapter(grouped, page=page)
            got = self.run_replay(reference, indexes, prepared, adapter)
            self.assertEqual(expected[1:3], got[1:3], f"page {page}")
            self.assertEqual(got[0].protocol, greedy.PROTOCOL_V3)
            self.assertTrue(all(row["protocol"] == greedy.PROTOCOL_V3 for row in got[3]))
            # Every non-L request is v1's, in v1's order, and each visits every part.
            self.assertEqual([call for call in adapter.calls if call[1] != "L"], plain.calls)
            self.assertEqual(got[0].part_request_count, got[0].request_count * len(indexes))
            summaries.append(got[0])
        return expected[0], summaries

    def test_listing_equals_v1_with_paging_cap_and_mismatches(self):
        profile = base.KaijuProfile(mode="greedy", mismatches=1, min_length=7, min_score=10, max_evalue=1e20)
        objects = [("x", [ALPHABET[:12]]), ("short", None), ("y", [ALPHABET[4:]]), ("w", [ALPHABET[:10] + "W" + ALPHABET[11]])]
        plain, summaries = self.compare(self.many_taxa(), objects, profile)
        self.assertEqual(plain.classified, 3)
        small, large = summaries[0], summaries[-1]
        # Page 1 needs many pages; page 64 one page per chosen match.
        self.assertGreater(small.listing_requests, large.listing_requests)
        self.assertGreater(large.listing_requests, 0)
        # Occurrences are listed only for the chosen matches, and far fewer than v1 listed.
        self.assertLess(small.listed_occurrences, 3 * 61)

    def test_lockstep_sessions_with_listing(self):
        records = self.many_taxa()
        objects = [("x", [ALPHABET[:12]]), ("short", None), ("y", [ALPHABET[4:]]), ("v", [ALPHABET[:12], ALPHABET[2:14]])]
        profile = base.KaijuProfile(mode="greedy", mismatches=1, min_length=7, min_score=10, max_evalue=1e20)
        reference, indexes, grouped = self.reference(records)
        prepared, _ = self.prepare(reference, objects, profile=profile)
        expected = self.run_replay(reference, indexes, prepared, FakeAdapter(grouped))
        adapter = ListingSessionAdapter(grouped, page=2)
        adapter.greedy_resident_budget_mb = 0
        got = self.run_replay(reference, indexes, prepared, adapter)
        self.assertEqual(expected[1:3], got[1:3])
        self.assertEqual((got[0].resident_parts, got[0].lockstep_objects), (0, len(objects)))
        self.assertTrue(all(session.closed and session.aborted is None for session in adapter.sessions))

    def test_suffix_rows_in_interval_answers_are_rejected(self):
        reference, indexes, grouped = self.reference([("a", "p_110", ALPHABET), ("b", "q_210", ALPHABET)])
        prepared, _ = self.prepare(reference, [("x", [ALPHABET])])
        # A v3 answer that still lists occurrences (the v1 rows) for A is not accepted.
        adapter = ListingAdapter(grouped)
        adapter.run_frontier = lambda **kw: FakeAdapter.run_frontier(adapter, **kw)
        with self.assertRaisesRegex(greedy.GreedyReplayError, "Suffix ordinal"):
            self.run_replay(reference, indexes, prepared, adapter)

    def test_listing_that_disagrees_with_the_interval_answer_is_rejected(self):
        reference, indexes, grouped = self.reference([("a", "p_110", ALPHABET), ("b", "q_210", ALPHABET)])
        prepared, _ = self.prepare(reference, [("x", [ALPHABET])])

        def drop_listed_interval(kind, part, text):
            if kind != "L" or part != "b":
                return text
            rows = [line.split("\t") for line in text.splitlines()]
            return "".join("\t".join(row[:3] + [str(int(row[2]) + 1), "0", "0", "0"]) + "\n" if row[0] == "E"
                           else "" if row[0] == "S" else "\t".join(row) + "\n" for row in rows)
        adapter = ListingAdapter(grouped, listing_corrupt=drop_listed_interval)
        with self.assertRaisesRegex(greedy.GreedyReplayError, "disagree with the part's interval"):
            self.run_replay(reference, indexes, prepared, adapter)

    def test_short_or_long_pages_are_rejected(self):
        reference, indexes, grouped = self.reference([("a", "p_110", ALPHABET), ("a", "r_111", ALPHABET), ("b", "q_210", ALPHABET)])
        prepared, _ = self.prepare(reference, [("x", [ALPHABET])])

        def drop_one(kind, part, text):
            lines = text.splitlines(True)
            if kind == "L" and part == "a":
                lines = [line for index, line in enumerate(lines) if index != 1]
            return "".join(lines)
        with self.assertRaisesRegex(greedy.GreedyReplayError, "Incomplete native suffix interval"):
            self.run_replay(reference, indexes, prepared, ListingAdapter(grouped, listing_corrupt=drop_one))
        with self.assertRaisesRegex(greedy.GreedyReplayError, "page size"):
            self.run_replay(reference, indexes, prepared, ListingAdapter(grouped, page=0))


if __name__ == "__main__":
    unittest.main()
