"""MetaGenus's statistics against values worked out by hand and against trying every case (tests/runtime/check_metagenus_statistics.py
compares them with numpy and with published values)."""
from fractions import Fraction
from itertools import combinations, permutations
import math
import random
import unittest

from metapool.genus import diversity


def by_trying_all(counts, depth, value):
    """The mean of value(reads drawn of each ASV) over every way to draw `depth` reads."""
    reads = [place for place, count in enumerate(counts) for _ in range(count)]
    drawn = [[chosen.count(place) for place in range(len(counts))] for chosen in combinations(reads, depth)]
    return math.fsum(value(one) for one in drawn) / len(drawn)


class OneSampleTests(unittest.TestCase):
    def test_the_indices_of_a_sample_worked_out_by_hand(self):
        found = diversity.alpha([1, 1, 2, 0])       # shares 1/4, 1/4, 1/2
        self.assertEqual(found["observed"], 3)
        self.assertAlmostEqual(found["shannon"], 1.5 * math.log(2))
        self.assertAlmostEqual(found["simpson"], 1 - 6 / 16)
        self.assertAlmostEqual(found["evenness"], 1.5 * math.log(2) / math.log(3))

    def test_one_asv_or_none_is_no_diversity(self):
        self.assertEqual(diversity.alpha([7]), {"observed": 1, "shannon": 0.0, "simpson": 0.0, "evenness": 0.0})
        self.assertEqual(diversity.alpha([0, 0]), {"observed": 0, "shannon": 0.0, "simpson": 0.0, "evenness": 0.0})
        self.assertNotIn("-", str(diversity.alpha([7])["shannon"]))     # no -0.0 in a table

    def test_the_expected_number_of_asvs_is_the_mean_over_every_way_to_draw(self):
        for counts in ([3, 2, 1], [5, 1, 1, 1], [4, 0, 4]):
            for depth in range(sum(counts) + 1):
                with self.subTest(counts=counts, depth=depth):
                    self.assertAlmostEqual(diversity.expected(counts, depth),
                                           by_trying_all(counts, depth, lambda one: sum(count > 0 for count in one)))

    def test_more_reads_than_there_are_cannot_be_drawn(self):
        with self.assertRaises(ValueError):
            diversity.expected([3, 2], 6)

    def test_the_curve_ends_at_every_read_and_every_asv(self):
        points = diversity.curve([500, 300, 5, 1, 0])
        self.assertEqual(points[-1], (806, 4.0))
        self.assertEqual(points, sorted(points))
        self.assertEqual(diversity.curve([1]), [(1, 1.0)])


class DrawingTests(unittest.TestCase):
    def test_a_drawing_has_the_asked_reads_and_never_more_than_there_are(self):
        source, counts = random.Random(5), [40, 0, 3, 1, 900]
        for depth in (1, 10, 500, 943, 944):
            found = diversity.draw(counts, depth, source)
            self.assertEqual(sum(found.values()), depth)
            self.assertTrue(all(0 < taken <= counts[place] for place, taken in found.items()))
        self.assertEqual(diversity.draw(counts, 944, source), {0: 40, 2: 3, 3: 1, 4: 900})

    def test_drawings_follow_the_hypergeometric_distribution(self):
        """Every number of the first ASV among 6 of 5 + 7 reads, against its probability: chi-square with 5 degrees of freedom."""
        source, times = random.Random(20261224), 20000
        seen = [0] * 6
        for _ in range(times):
            seen[diversity.draw([5, 7], 6, source).get(0, 0)] += 1
        wanted = [times * math.comb(5, taken) * math.comb(7, 6 - taken) / math.comb(12, 6) for taken in range(6)]
        self.assertLess(sum((one - two) ** 2 / two for one, two in zip(seen, wanted)), 20.5)      # p = 0.001

    def test_the_averages_are_those_of_every_way_to_draw(self):
        samples, depth = [[4, 2, 0], [1, 3, 3]], 4
        alphas, distances = diversity.rarefied(samples, depth, 4000, 1)
        for counts, found in zip(samples, alphas):
            for name in ("observed", "shannon", "simpson"):
                self.assertAlmostEqual(found[name], by_trying_all(counts, depth, lambda one: diversity.alpha(one)[name]), delta=0.02)
        ways = [[[chosen.count(place) for place in range(3)] for chosen in combinations([place for place, count in enumerate(counts) for _ in range(count)], depth)]
                for counts in samples]
        pairs = [(one, two) for one in ways[0] for two in ways[1]]
        bray = math.fsum(1 - sum(map(min, one, two)) / depth for one, two in pairs) / len(pairs)
        jaccard = math.fsum(1 - sum(a > 0 and b > 0 for a, b in zip(one, two)) / sum(a > 0 or b > 0 for a, b in zip(one, two)) for one, two in pairs) / len(pairs)
        self.assertAlmostEqual(distances["bray-curtis"][0][1], bray, delta=0.02)
        self.assertAlmostEqual(distances["jaccard"][1][0], jaccard, delta=0.02)
        self.assertEqual(distances["jaccard"][0][0], 0.0)

    def test_the_same_seed_gives_the_same_numbers(self):
        samples = [[40, 20, 3, 0], [10, 30, 3, 9], [1, 2, 50, 4]]
        self.assertEqual(diversity.rarefied(samples, 30, 20, 7), diversity.rarefied(samples, 30, 20, 7))
        self.assertNotEqual(diversity.rarefied(samples, 30, 20, 7), diversity.rarefied(samples, 30, 20, 8))

    def test_the_whole_sample_drawn_is_the_sample_itself(self):
        alphas, distances = diversity.rarefied([[2, 2, 0], [0, 2, 2]], 4, 3, 1)
        self.assertEqual(alphas[0], diversity.alpha([2, 2, 0]))
        self.assertEqual((distances["bray-curtis"][0][1], distances["jaccard"][0][1]), (0.5, 2 / 3))


class SamplesTogetherTests(unittest.TestCase):
    def test_points_of_a_plane_come_back_from_their_distances(self):
        source = random.Random(3)
        points = [(source.uniform(-3, 3), source.uniform(-1, 1)) for _ in range(7)]
        places, shares = diversity.pcoa([[math.dist(one, two) for two in points] for one in points])
        self.assertEqual(len(shares), 2)
        self.assertAlmostEqual(sum(shares), 1.0)
        self.assertGreater(shares[0], shares[1])
        for one, two in combinations(range(7), 2):
            self.assertAlmostEqual(math.dist(places[one], places[two]), math.dist(points[one], points[two]))

    def test_equal_samples_have_no_axes(self):
        self.assertEqual(diversity.pcoa([[0.0] * 3 for _ in range(3)]), ([[], [], []], []))

    def test_two_eigenvalues_of_one_size_and_different_signs_are_told_apart(self):
        values, vectors = diversity._eigen([[0.0, 2.0], [2.0, 0.0]])
        self.assertEqual(sorted(round(value, 12) for value in values), [-2.0, 2.0])
        for value, (one, two) in zip(values, vectors):
            self.assertAlmostEqual(2 * two, value * one)
            self.assertAlmostEqual(2 * one, value * two)

    def test_the_test_of_groups_worked_out_by_hand_and_over_every_way(self):
        points, groups = [0.0, 1.0, 2.0, 10.0, 11.0, 13.0], list("aaabbb")
        distances = [[abs(one - two) for two in points] for one in points]
        found = diversity.permanova(distances, groups, 999, 1)
        # one coordinate and Euclidean distances: pseudo-F is the F of the analysis of variance
        means = [1.0, 34 / 3]
        within = sum((point - means[group == "b"]) ** 2 for point, group in zip(points, groups))
        whole = sum((point - sum(points) / 6) ** 2 for point in points)
        self.assertAlmostEqual(found["f"], (whole - within) / (within / 4))
        self.assertAlmostEqual(found["r2"], 1 - within / whole)
        self.assertEqual((found["exact"], found["permutations"], found["groups"]), (True, 20, {"a": 3, "b": 3}))
        self.assertAlmostEqual(found["p"], 2 / 20)              # only this parting, and the same with the groups swapped
        self.assertAlmostEqual(found["least"], 2 / 20)

    def test_the_exact_p_is_that_of_every_order_of_the_groups(self):
        source = random.Random(11)
        points, groups = [source.random() for _ in range(7)], "aabbccc"
        distances = [[abs(one - two) for two in points] for one in points]
        found = diversity.permanova(distances, groups, 999, 1)

        def f(order):
            return diversity.permanova(distances, order, 210, 1)["f"]
        orders = set(permutations(groups))
        self.assertEqual((found["permutations"], len(orders)), (210, 210))
        self.assertAlmostEqual(found["p"], sum(f(order) >= found["f"] * (1 - 1e-9) for order in orders) / 210)
        self.assertAlmostEqual(found["least"], 2 / 210)         # the groups of two may change places

    def test_the_least_p_of_a_drawn_test_is_that_of_one_draw(self):
        """How many ways are alike bounds the exact test only: drawn, p can be lower than that share."""
        source = random.Random(3)
        points = [source.gauss(0, 1) for _ in range(20)]
        distances = [[abs(one - two) for two in points] for one in points]
        found = diversity.permanova(distances, ["a", "b"] * 10, 199, 5)
        self.assertEqual((found["exact"], found["least"]), (False, 1 / 200))
        self.assertGreaterEqual(found["p"], found["least"])

    def test_only_a_way_as_extreme_counts_as_a_tie(self):
        """Eight samples whose within-group sums lie a tenth of a billionth apart: a wider allowance counted two
        ways that are less extreme among the ties and gave p = 0.057 where it is 0.029."""
        rows = [[90000, 0, 10000, 0]] * 3 + [[40001, 40000, 9999, 10000]] \
            + [[0, 90000, 10000, 0]] * 3 + [[40001, 40000, 10000, 9999]]
        apart = lambda one, two: sum(abs(a - b) for a, b in zip(one, two)) / (sum(one) + sum(two))
        distances = [[apart(one, two) for two in rows] for one in rows]
        found = diversity.permanova(distances, ["A"] * 4 + ["B"] * 4, 999, 1)
        self.assertEqual((found["exact"], found["permutations"]), (True, 70))
        exact = [[Fraction(sum(abs(a - b) for a, b in zip(one, two)), sum(one) + sum(two)) for two in rows] for one in rows]

        def inside(places):
            others = [place for place in range(8) if place not in places]
            return sum(sum(exact[a][b] ** 2 for a, b in combinations(group, 2)) / len(group) for group in (places, others))
        seen = inside(tuple(range(4)))
        ways = [way for way in combinations(range(8), 4) if inside(way) <= seen]
        self.assertEqual((len(ways), found["p"]), (2, 2 / 70))

    def test_many_samples_are_tested_by_drawing(self):
        source = random.Random(2)
        points = [source.gauss(0, 1) for _ in range(20)]
        distances = [[abs(one - two) for two in points] for one in points]
        found = diversity.permanova(distances, ["a", "b"] * 10, 199, 5)
        self.assertEqual((found["exact"], found["permutations"], found["least"]), (False, 199, 1 / 200))
        self.assertTrue(0.05 < found["p"] <= 1)
        self.assertEqual(found, diversity.permanova(distances, ["a", "b"] * 10, 199, 5))
        apart = [[abs(one - two) + 5 * (place % 2 != other % 2) for other, two in enumerate(points)] for place, one in enumerate(points)]
        self.assertAlmostEqual(diversity.permanova(apart, ["a", "b"] * 10, 199, 5)["p"], 1 / 200)

    def test_groups_that_cannot_be_tested_are_refused(self):
        distances = [[0.0, 1.0, 1.0], [1.0, 0.0, 1.0], [1.0, 1.0, 0.0]]
        for groups in ("aaa", "aab"):
            with self.assertRaises(ValueError):
                diversity.permanova(distances, groups, 99, 1)

    def test_the_work_is_stopped_between_the_drawings(self):
        class Stopped(Exception):
            pass

        def stop():
            raise Stopped
        with self.assertRaises(Stopped):
            diversity.rarefied([[5, 5], [5, 5]], 5, 100, 1, stop)
        points = [[abs(one - two) for two in range(20)] for one in range(20)]
        with self.assertRaises(Stopped):
            diversity.permanova(points, ["a", "b"] * 10, 99, 1, stop)


if __name__ == "__main__":
    unittest.main()
