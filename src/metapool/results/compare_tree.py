"""The taxon tree of several finished samples for the comparative Krona.

Each sample's report keeps its lineages in results.sqlite (report.py, ranks.py): ``lineage``
holds every observed taxid with all its ancestors, ``taxa_detail`` the reads (pairs) at each
final taxid. The trees of the compared samples are joined by taxid. A node's count is its
clade total, one per sample: the reads of the taxon and of everything below it, as Krona
shows them. The centre of the chart is every read of each sample: the children of the NCBI
root, plus «Unclassified». The reports are opened read-only; nothing here changes a result.

Where two samples' taxonomies give a taxid different parents, the first sample's parent is
kept and the number of such taxa is reported (each sample's own lineage is acyclic and
contains all ancestors, so the joined tree is acyclic too; a cycle is still refused).

Colours: the Okabe-Ito palette (Okabe & Ito, 2008) without its yellow (too light on white)
and black, checked with a colour-vision validator for protanopia and deuteranopia:

  samples only           vermillion, blue, bluish green, orange, sky blue, reddish purple (up to 6);
  samples and controls   samples warm (vermillion, orange, reddish purple), controls cool
                         (blue, sky blue, bluish green), up to 3 each;
  more than that         replicates combined into two groups: samples vermillion, controls blue.

The fold view colours a taxon by log2 of its mean share in the first group (the samples, or
the first of two samples) over that in the second: seven steps, 2x, 4x and 8x each way, from
the second group's colour through grey to the first's (mixed in OKLab).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import hashlib
import json
import math
from pathlib import Path

VERMILLION, BLUE, BLUISH_GREEN = "#D55E00", "#0072B2", "#009E73"
ORANGE, SKY_BLUE, REDDISH_PURPLE = "#E69F00", "#56B4E9", "#CC79A7"
SAMPLES_ONLY = (VERMILLION, BLUE, BLUISH_GREEN, ORANGE, SKY_BLUE, REDDISH_PURPLE)
WARM = (VERMILLION, ORANGE, REDDISH_PURPLE)
COOL = (BLUE, SKY_BLUE, BLUISH_GREEN)
GROUP_COLOURS = (VERMILLION, BLUE)
GREY = "#C9C7C0"
# log2 thresholds of the fold view: bin 0 is >= 8x more in the second group, bin 6 >= 8x more in the first.
FOLD_STEPS = (2.0, 4.0, 8.0)


@dataclass
class SampleTree:
    """One sample's lineages and reads, from its report folder."""
    label: str
    objects: int
    classified: int
    object_type: str
    parents: dict[int, int]
    ranks: dict[int, str]
    names: dict[int, str]
    counts: dict[int, int]
    database: dict = field(default_factory=dict)
    search_mode: str | None = None
    summary_sha256: str = ""


@dataclass
class JoinedTree:
    """Nodes in an order where a parent always comes before its children; node 0 is the centre."""
    taxid: list[str]
    parent: list[int]
    name: list[str]
    rank: list[str]
    counts: list[list[int]]
    conflicts: int = 0

    def as_json(self) -> dict:
        return {"taxid": self.taxid, "parent": self.parent, "name": self.name, "rank": self.rank,
                "counts": self.counts}


def read_tree(report: str | Path, label: str) -> SampleTree:
    """The lineages and final-taxid counts of one report folder (results.sqlite, summary.json)."""
    from metapool.results.report import _open_report
    report = Path(report)
    raw = (report / "summary.json").read_bytes()
    summary = json.loads(raw.decode("utf-8"))
    db = _open_report(report)
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lineage'").fetchone() is None:
            raise ValueError(f"{report} has no lineages (made by an earlier version or without nodes.dmp)")
        parents, ranks, names = {}, {}, {}
        for taxid, parent, rank, name in db.execute("SELECT taxid, parent, rank, name FROM lineage"):
            parents[int(taxid)], ranks[int(taxid)], names[int(taxid)] = int(parent), rank, name
        counts = {int(taxid): int(objects) for taxid, objects in db.execute("SELECT taxid, objects FROM taxa_detail")}
    finally:
        db.close()
    objects, classified = int(summary["objects"]), int(summary["classified"])
    if objects <= 0 or not 0 <= classified <= objects or sum(counts.values()) != classified:
        raise ValueError(f"{report}: the classified reads do not add up")
    missing = sorted(set(counts) - set(parents))
    if missing:
        raise ValueError(f"{report}: taxid {missing[0]} has no lineage")
    provenance = summary.get("provenance") or {}
    database = provenance.get("database") or {}
    return SampleTree(label=label, objects=objects, classified=classified,
                      object_type=str(summary.get("object_type") or "read"), parents=parents, ranks=ranks,
                      names=names, counts=counts,
                      database={"db_id": database.get("db_id"), "manifest_sha256": database.get("manifest_sha256"),
                                "taxonomy_sha256": (database.get("taxonomy") or {}).get("sha256")},
                      search_mode=(provenance.get("profile") or {}).get("mode"),
                      summary_sha256=hashlib.sha256(raw).hexdigest())


def join_trees(trees: list[SampleTree], *, root_name: str = "All reads",
               unclassified_name: str = "Unclassified") -> JoinedTree:
    """One tree for all samples, with every node's clade total in each sample."""
    if not trees:
        raise ValueError("No samples to join")
    parents: dict[int, int] = {}
    ranks: dict[int, str] = {}
    names: dict[int, str] = {}
    conflicting: set[int] = set()
    for tree in trees:
        for taxid, parent in tree.parents.items():
            if taxid not in parents:
                parents[taxid], ranks[taxid], names[taxid] = parent, tree.ranks[taxid], tree.names[taxid]
            elif (parents[taxid], ranks[taxid], names[taxid]) != (parent, tree.ranks[taxid], tree.names[taxid]):
                conflicting.add(taxid)
    roots = {taxid for taxid, parent in parents.items() if parent == taxid}
    for taxid, parent in parents.items():
        if parent not in parents:
            raise ValueError(f"Taxid {taxid} has a parent ({parent}) without a lineage")
    totals: dict[int, list[int]] = {}
    for index, tree in enumerate(trees):
        for taxid, count in tree.counts.items():
            node, steps = taxid, 0
            while node not in roots:
                totals.setdefault(node, [0] * len(trees))[index] += count
                node, steps = parents[node], steps + 1
                if steps > len(parents):
                    raise ValueError(f"Taxonomy cycle at taxid {taxid}")
    children: dict[int, list[int]] = {}
    for taxid in totals:
        parent = parents[taxid]
        children.setdefault(-1 if parent in roots else parent, []).append(taxid)
    joined = JoinedTree(taxid=[""], parent=[-1], name=[root_name], rank=[""],
                        counts=[[tree.objects for tree in trees]], conflicts=len(conflicting))
    queue = deque([(-1, 0)])
    while queue:
        key, index = queue.popleft()
        for taxid in sorted(children.get(key, ())):
            joined.taxid.append(str(taxid))
            joined.parent.append(index)
            joined.name.append(names[taxid])
            joined.rank.append(ranks[taxid])
            joined.counts.append(totals[taxid])
            queue.append((taxid, len(joined.taxid) - 1))
        if key == -1:
            unclassified = [tree.objects - tree.classified for tree in trees]
            if any(unclassified):
                joined.taxid.append("")
                joined.parent.append(0)
                joined.name.append(unclassified_name)
                joined.rank.append("")
                joined.counts.append(unclassified)
    return joined


def series_colours(roles: list[str]) -> tuple[list[str | None], str | None]:
    """The colour of each compared sample (roles «sample» or «control», in the order given) and
    how the chart shows them: «each» (own colours), «groups» (replicates combined) or None
    (no chart: more than six samples and no control)."""
    samples = [index for index, role in enumerate(roles) if role == "sample"]
    controls = [index for index, role in enumerate(roles) if role == "control"]
    if len(samples) + len(controls) != len(roles):
        raise ValueError("A role is «sample» or «control»")
    colours: list[str | None] = [None] * len(roles)
    if not controls:
        if len(samples) > len(SAMPLES_ONLY):
            return colours, None
        for number, index in enumerate(samples):
            colours[index] = SAMPLES_ONLY[number]
        return colours, "each"
    if len(samples) <= len(WARM) and len(controls) <= len(COOL):
        for number, index in enumerate(samples):
            colours[index] = WARM[number]
        for number, index in enumerate(controls):
            colours[index] = COOL[number]
        return colours, "each"
    for index in samples:
        colours[index] = GROUP_COLOURS[0]
    for index in controls:
        colours[index] = GROUP_COLOURS[1]
    return colours, "groups"


def _linear(channel: float) -> float:
    return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4


def _gamma(channel: float) -> float:
    channel = min(max(channel, 0.0), 1.0)
    return 12.92 * channel if channel <= 0.0031308 else 1.055 * channel ** (1 / 2.4) - 0.055


def to_oklab(colour: str) -> tuple[float, float, float]:
    """sRGB hex -> OKLab (Ottosson, 2020)."""
    r, g, b = (_linear(int(colour[i:i + 2], 16) / 255) for i in (1, 3, 5))
    lightness = (0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b) ** (1 / 3)
    medium = (0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b) ** (1 / 3)
    short = (0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b) ** (1 / 3)
    return (0.2104542553 * lightness + 0.7936177850 * medium - 0.0040720468 * short,
            1.9779984951 * lightness - 2.4285922050 * medium + 0.4505937099 * short,
            0.0259040371 * lightness + 0.7827717662 * medium - 0.8086757660 * short)


def from_oklab(lab: tuple[float, float, float]) -> str:
    big_l, a, b = lab
    lightness = (big_l + 0.3963377774 * a + 0.2158037573 * b) ** 3
    medium = (big_l - 0.1055613458 * a - 0.0638541728 * b) ** 3
    short = (big_l - 0.0894841775 * a - 1.2914855480 * b) ** 3
    rgb = (4.0767416621 * lightness - 3.3077115913 * medium + 0.2309699292 * short,
           -1.2684380046 * lightness + 2.6097574011 * medium - 0.3413193965 * short,
           -0.0041960863 * lightness - 0.7034186147 * medium + 1.7076147010 * short)
    return "#" + "".join(f"{round(_gamma(channel) * 255):02X}" for channel in rgb)


def mix(first: str, second: str, share: float) -> str:
    """`share` of the way from `first` to `second`, in OKLab."""
    one, two = to_oklab(first), to_oklab(second)
    return from_oklab(tuple(x + (y - x) * share for x, y in zip(one, two)))


def fold_colours(first: str = GROUP_COLOURS[0], second: str = GROUP_COLOURS[1], grey: str = GREY) -> list[str]:
    """Seven colours from «8x or more in the second group» to «8x or more in the first»."""
    return [second, mix(grey, second, 2 / 3), mix(grey, second, 1 / 3), grey,
            mix(grey, first, 1 / 3), mix(grey, first, 2 / 3), first]


def fold_bin(log2_ratio: float) -> int:
    """The step of the fold view (0-6) for log2(first / second); the same rule as the chart's script."""
    if math.isnan(log2_ratio):
        raise ValueError("No ratio")
    steps = [math.log2(step) for step in FOLD_STEPS]
    if log2_ratio <= -steps[2]:
        return 0
    if log2_ratio <= -steps[1]:
        return 1
    if log2_ratio <= -steps[0]:
        return 2
    if log2_ratio < steps[0]:
        return 3
    if log2_ratio < steps[1]:
        return 4
    if log2_ratio < steps[2]:
        return 5
    return 6
