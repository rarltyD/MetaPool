"""How many kinds of bacteria a sample has and how far samples are from each other, from the published table alone.

Samples have different numbers of reads, and the more reads, the more ASVs are found. So the samples are compared at one
depth: as many reads are drawn from each, `draws` times, and the values are averaged (rarefaction; a single draw would
throw the rest of the reads away). The richness curve needs no drawing: the expected number is exact (Hurlbert 1971).
Chao1 and ACE are not here: they count sequences seen once, and the denoiser has taken those away.

Standard library only. Checked against numpy and against values worked out by hand: tests/unit/test_metagenus_statistics.py,
tests/runtime/check_metagenus_statistics.py.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from itertools import combinations
import math
import random

CURVE = 20  # points of a richness curve


# --- one sample ----------------------------------------------------------------------------------------------------

def alpha(counts: Sequence[int]) -> dict[str, float]:
    """ASVs seen, Shannon's index (natural logarithm), Simpson's 1 - sum(p²), Pielou's evenness (Shannon / its largest)."""
    total = sum(counts)
    shares = [count / total for count in counts if count]
    shannon = -math.fsum(share * math.log(share) for share in shares)
    return {"observed": len(shares), "shannon": shannon + 0.0, "simpson": 1 - math.fsum(share * share for share in shares) if shares else 0.0,
            "evenness": shannon / math.log(len(shares)) if len(shares) > 1 else 0.0}


def expected(counts: Sequence[int], depth: int) -> float:
    """The number of ASVs to be expected among `depth` reads of the sample."""
    total = sum(counts)
    if not 0 <= depth <= total:
        raise ValueError("The depth is larger than the sample")
    every = _choose(total, depth)
    return math.fsum(1 - (math.exp(_choose(total - count, depth) - every) if total - count >= depth else 0.0) for count in counts if count)


def curve(counts: Sequence[int]) -> list[tuple[int, float]]:
    """Points of the richness curve, nearer to each other at its steep beginning."""
    total = sum(counts)
    depths = sorted({round(total * (step / CURVE) ** 2) for step in range(1, CURVE + 1)} - {0})
    return [(depth, expected(counts, depth)) for depth in depths]


def _choose(whole: int, part: int) -> float:
    """The logarithm of the number of ways to choose `part` of `whole`."""
    return math.lgamma(whole + 1) - math.lgamma(part + 1) - math.lgamma(whole - part + 1)


# --- drawing -------------------------------------------------------------------------------------------------------

def draw(counts: Sequence[int], depth: int, source: random.Random) -> dict[int, int]:
    """`depth` reads of the sample without putting any back: {place of the ASV: reads}."""
    rest, left, found = sum(counts), depth, {}
    for place, count in enumerate(counts):
        if not left:
            break
        if count:
            rest -= count
            taken = _of_these(count, rest, left, source)
            if taken:
                found[place] = taken
                left -= taken
    return found


def _of_these(good: int, bad: int, drawn: int, source: random.Random) -> int:
    """How many of `drawn` reads are of the `good` ones when `bad` others are there (hypergeometric): the numbers are
    tried from the likeliest outwards until their probabilities pass a random number."""
    low, high = max(0, drawn - bad), min(drawn, good)
    if low == high:
        return low
    up = down = (drawn + 1) * (good + 1) // (good + bad + 2)
    here = math.exp(_choose(good, up) + _choose(bad, drawn - up) - _choose(good + bad, drawn))
    above = below = here
    left = source.random() - here
    while left >= 0:
        if up == high and down == low:  # the probabilities add up to 1 but for rounding
            return (drawn + 1) * (good + 1) // (good + bad + 2)
        if up < high:
            above *= (good - up) * (drawn - up) / ((up + 1) * (bad - drawn + up + 1))
            up += 1
            left -= above
            if left < 0:
                return up
        if down > low:
            below *= down * (bad - drawn + down) / ((good - down + 1) * (drawn - down + 1))
            down -= 1
            left -= below
            if left < 0:
                return down
    return up


def rarefied(samples: list[Sequence[int]], depth: int, draws: int, seed: int,
             check: Callable[[], None] = lambda: None) -> tuple[list[dict[str, float]], dict[str, list[list[float]]]]:
    """The averages over `draws` drawings of `depth` reads: alpha() of every sample, and the distances of every two,
    Bray-Curtis (1 - the reads they share / depth) and Jaccard (1 - ASVs in both / ASVs in either)."""
    source, size = random.Random(seed), len(samples)
    alphas = [dict.fromkeys(("observed", "shannon", "simpson", "evenness"), 0.0) for _ in samples]
    distances = {name: [[0.0] * size for _ in samples] for name in ("bray-curtis", "jaccard")}
    for _ in range(draws):
        check()
        drawn = [draw(counts, depth, source) for counts in samples]
        for sums, found in zip(alphas, drawn):
            for name, value in alpha(list(found.values())).items():
                sums[name] += value
        for one, two in combinations(range(size), 2):
            few, many = sorted((drawn[one], drawn[two]), key=len)
            both = [min(count, many[place]) for place, count in few.items() if place in many]
            distances["bray-curtis"][one][two] += 1 - sum(both) / depth
            distances["jaccard"][one][two] += 1 - len(both) / (len(few) + len(many) - len(both))
    for sums in alphas:
        for name in sums:
            sums[name] /= draws
    for matrix in distances.values():
        for one, two in combinations(range(size), 2):
            matrix[one][two] = matrix[two][one] = matrix[one][two] / draws
    return alphas, distances


# --- samples together ----------------------------------------------------------------------------------------------

def pcoa(distances: list[list[float]], axes: int = 5) -> tuple[list[list[float]], list[float]]:
    """Principal coordinates (Gower 1966): for every sample its place on the first axes, and the share of the variation each
    axis has. The share is of the positive eigenvalues; the negative ones, which Bray-Curtis may give, are no axes."""
    size = len(distances)
    squares = [[-0.5 * value * value for value in row] for row in distances]
    means = [math.fsum(row) / size for row in squares]
    middle = math.fsum(means) / size
    values, vectors = _eigen([[value - means[one] - means[two] + middle for two, value in enumerate(row)]
                              for one, row in enumerate(squares)])
    order = sorted(range(size), key=lambda place: -values[place])
    whole = math.fsum(value for value in values if value > 0)
    order = [place for place in order if whole and values[place] > 1e-9 * whole][:axes]
    places = [[vectors[axis][sample] * math.sqrt(values[axis]) for axis in order] for sample in range(size)]
    return places, [values[axis] / whole for axis in order]


def _eigen(matrix: list[list[float]]) -> tuple[list[float], list[list[float]]]:
    """Eigenvalues and eigenvectors (a list of each) of a symmetric matrix, by Jacobi's rotations of its columns until every
    two are at right angles (Hestenes 1958). The matrix is moved up by more than its largest eigenvalue first: then all are
    positive, and two of one size and different signs are not mixed."""
    size = len(matrix)
    shift = max(math.fsum(map(abs, row)) for row in matrix) or 1.0
    turned = [[value + (shift if one == two else 0.0) for two, value in enumerate(row)] for one, row in enumerate(matrix)]
    vectors = [[float(one == two) for two in range(size)] for one in range(size)]
    for _ in range(60):
        largest = 0.0
        for one, two in combinations(range(size), 2):
            first, second = turned[one], turned[two]
            length_1, length_2, together = math.sumprod(first, first), math.sumprod(second, second), math.sumprod(first, second)
            slant = abs(together) / math.sqrt(length_1 * length_2) if length_1 and length_2 else 0.0
            if slant <= 1e-15:
                continue
            largest = max(largest, slant)
            half = (length_2 - length_1) / (2 * together)
            tangent = math.copysign(1.0, half) / (abs(half) + math.hypot(1.0, half))
            cosine = 1 / math.hypot(1.0, tangent)
            sine = cosine * tangent
            for rows in (turned, vectors):
                first, second = rows[one], rows[two]
                rows[one] = [cosine * a - sine * b for a, b in zip(first, second)]
                rows[two] = [sine * a + cosine * b for a, b in zip(first, second)]
        if largest < 1e-13:
            break
    return [math.sumprod(vector, column) - shift for vector, column in zip(vectors, turned)], vectors


def permanova(distances: list[list[float]], groups: Sequence[str], permutations: int, seed: int,
              check: Callable[[], None] = lambda: None) -> dict:
    """Whether samples of one group are nearer to each other than to the others (Anderson 2001): pseudo-F, the share of the
    variation the groups explain (R²), and p, the share of the ways to give the samples to the groups whose F is as large.
    When there are no more ways than `permutations`, all are tried and p is exact. `least`: p cannot be smaller with groups of
    these sizes."""
    size, names = len(groups), sorted(set(groups))
    members = [[place for place, group in enumerate(groups) if group == name] for name in names]
    if len(names) < 2 or min(map(len, members)) < 2:
        raise ValueError("The test needs at least two groups with at least two samples in each")
    squares = [[value * value for value in row] for row in distances]
    whole = math.fsum(squares[one][two] for one, two in combinations(range(size), 2)) / size

    def inside(chosen) -> float:
        return math.fsum(math.fsum(squares[one][two] for one, two in combinations(places, 2)) / len(places) for places in chosen)

    def ratio(within: float) -> float:
        return ((whole - within) / (len(names) - 1)) / (within / (size - len(names))) if within > 1e-300 else math.inf

    seen = inside(members)
    # F is as large when what is inside the groups is as small. `fsum` adds exactly, so two ways that give the
    # same sum differ by nothing or by the last bits of the divisions; a wider allowance would count a way that
    # is truly less extreme among the ties and raise p (a case has been seen crossing 0.05 that way).
    limit = seen + 8 * math.ulp(seen)
    sizes = [len(places) for places in members]
    ways = math.factorial(size) // math.prod(map(math.factorial, sizes))
    exact = ways <= permutations
    if exact:
        as_large = sum(inside(chosen) <= limit for chosen in _every_way(list(range(size)), sizes))
        chance = as_large / ways
    else:
        source, order, as_large = random.Random(seed), list(range(size)), 0
        for number in range(permutations):
            if number % 50 == 0:
                check()
            for place in range(size - 1, 0, -1):  # source.shuffle, written out: its way may change between Pythons
                other = int(source.random() * (place + 1))
                order[place], order[other] = order[other], order[place]
            start, chosen = 0, []
            for count in sizes:
                chosen.append(order[start:start + count])
                start += count
            as_large += inside(chosen) <= limit
        chance = (as_large + 1) / (permutations + 1)
    # groups of one size may change places: these ways part the samples just as well, whatever the samples are
    alike = math.prod(math.factorial(sizes.count(count)) for count in set(sizes))
    return {"groups": dict(zip(names, sizes)), "samples": size, "f": ratio(seen), "r2": 1 - seen / whole if whole else 0.0,
            "p": chance, "permutations": ways if exact else permutations, "exact": exact,
            # Drawn, the smallest p is that of one draw as extreme among them all; how many ways are alike bounds
            # the exact test only, and taking the larger of the two could name a least above the p just reported.
            "least": alike / ways if exact else 1 / (permutations + 1)}


def _every_way(places: list[int], sizes: list[int]):
    if len(sizes) == 1:
        yield [places]
        return
    for chosen in combinations(places, sizes[0]):
        taken = set(chosen)
        for rest in _every_way([place for place in places if place not in taken], sizes[1:]):
            yield [list(chosen), *rest]
