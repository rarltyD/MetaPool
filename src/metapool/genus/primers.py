"""Primers of the 16S and 18S genes and of the ITS region: the pairs in common use, and what the first letters of the reads say
about them.

An analysis has one pair. The letters between its primers are what is analysed, so a pair also says how long they may be; the
same letters are cut out of a reference of genes (reference.py), under the name of the region. Primers of the ITS region stand
in the genes beside it: what the reads have of those is cut off (ITSx, in route.py), and the reference stays whole.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import re

from metapool.genus.genes import GENES
from metapool.genus.words import GenusError

IUPAC = {"A": "A", "C": "C", "G": "G", "T": "T", "R": "AG", "Y": "CT", "S": "CG", "W": "AT", "K": "GT", "M": "AC",
         "B": "CGT", "D": "AGT", "H": "ACT", "V": "ACG", "N": "ACGT"}
_COMPLEMENT = str.maketrans("ACGTRYSWKMBDHVN", "TGCAYRSWMKVHDBN")
LATE = 12   # a primer that begins up to this many letters late is told from one that is not there
SOME = 0.1  # a share of the reads that is no chance: so many begin with these primers, or run the other way


@dataclass(frozen=True)
class Pair:
    key: str
    region: str    # the part of the gene; a reference is cut once for all pairs of a region that stand at the same places
    names: str
    forward: str
    reverse: str
    shortest: int  # letters between the primers
    longest: int
    gene: str = "16S"
    usual: int = 0          # letters between them in most of the organisms, where that is not the middle of the two lengths
    rarely: int = 0         # few organisms, one in fifty or fewer, have more letters between them than this (the ITS: not baker's yeast either)
    at_the_ends: bool = False   # of the ITS region itself: the reads have nothing of the genes beside it
    cut: str = ""           # what a reference cut for this pair is called, where it is another one than that of the region

    @property
    def cut_as(self) -> str:
        return self.cut or self.region

    @property
    def expected(self) -> int:
        return self.usual if self.shortest <= self.usual <= self.longest else (self.shortest + self.longest) // 2

    @property
    def beside(self) -> str:
        """The region ITSx finds in the reads of this pair, when they have parts of the genes beside it."""
        return self.region if self.gene == "ITS" and not self.at_the_ends else ""

    @property
    def tail(self) -> str:
        """The letters right before the reverse primer, where that stands at the very end of the 18S gene (EukBr, 1510R)."""
        return TAIL if self.gene == "18S" and reverse_complement(self.reverse).startswith(END) else ""


# The end of the 18S gene, nearly the same in all eukaryotes: TAIL, then the place of these primers. In SILVA 144 of 154,000 genes with
# the forward primer of V9 105,000 have most of the letters of the reverse one, and 17,000 more have TAIL and end there.
TAIL, END = "GTCGTAACAAGGTTTCC", "GTAGGTGAACC"
ITS_REGIONS = ("ITS1", "ITS2", "ITS")   # the last: from the end of the 18S gene to the beginning of the 28S, the 5.8S in between
# The letters: docs/amplicon_review.md, sections 1.1 and 1.2. The lengths are those between these primers in SILVA 144 (16S and 18S), in PR2 5.1.1
# (18S) and in the fungi of UNITE of 20.11.2026.
PAIRS = {pair.key: pair for pair in (
    Pair("V3-V4", "V3-V4", "341F/805R", "CCTACGGGNGGCWGCAG", "GACTACHVGGGTATCTAATCC", 350, 480),
    Pair("V4", "V4", "515F/806R", "GTGYCAGCMGCCGCGGTAA", "GGACTACNVGGGTWTCTAAT", 200, 300),
    Pair("V4-2011", "V4", "515F/806R (2011)", "GTGCCAGCMGCCGCGGTAA", "GGACTACHVGGGTWTCTAAT", 200, 300),
    Pair("V1-V2", "V1-V2", "27F/338R", "AGAGTTTGATCMTGGCTCAG", "TGCTGCCTCCCGTAGGAGT", 230, 400),
    Pair("V4-V5", "V4-V5", "515F/926R", "GTGYCAGCMGCCGCGGTAA", "CCGYCAATTYMTTTRAGTTT", 320, 430),
    Pair("V5-V7", "V5-V7", "799F/1193R", "AACMGGATTAGATACCCKG", "ACGTCATCCCCACCTTCC", 330, 440),
    Pair("18S-V4", "18S-V4", "TAReuk454FWD1/TAReukREV3", "CCAGCASCYGCGGTAATTCC", "ACTTTCGTTCTTGATYRA", 200, 700, "18S", 380, 500),
    Pair("18S-V4-528F", "18S-V4", "528F/706R", "GCGGTAATTCCAGCTCCAA", "AATCCRAGAATTTCACCTCT", 130, 630, "18S", 305, 430, cut="18S-V4-528F"),
    Pair("18S-V9", "18S-V9", "1391F/EukBr", "GTACACACCGCCCGTC", "TGATCCTTCTGCAGGTTCACCTAC", 70, 240, "18S", 130, 160),
    Pair("18S-V9-1389F", "18S-V9", "1389F/1510R", "TTGTACACACCGCCC", "CCTTCYGCAGGTTCACCTAC", 70, 240, "18S", 132, 160),
    Pair("18S-V8-V9", "18S-V8-V9", "V8f/1510r", "ATAACAGGTCTGTGATGCCCT", "CCTTCYGCAGGTTCACCTAC", 200, 600, "18S", 330, 530),
    Pair("ITS1F-ITS2", "ITS1", "ITS1F/ITS2", "CTTGGTCATTTAGAGGAAGTAA", "GCTGCGTTCTTCATCGATGC", 100, 700, "ITS", 240, 560),
    Pair("ITS5-ITS2", "ITS1", "ITS5/ITS2", "GGAAGTAAAAGTCGTAACAAGG", "GCTGCGTTCTTCATCGATGC", 90, 700, "ITS", 240, 520),
    Pair("ITS1-ITS2", "ITS1", "ITS1/ITS2", "TCCGTAGGTGAACCTGCGG", "GCTGCGTTCTTCATCGATGC", 70, 700, "ITS", 220, 415),
    Pair("BITS-B58S3", "ITS1", "BITS/B58S3", "ACCTGCGGARGGATC", "GAGATCCRTTGYTRAAAGTT", 50, 650, "ITS", 185, 380, at_the_ends=True),
    Pair("ITS3-ITS4", "ITS2", "ITS3/ITS4", "GCATCGATGAAGAACGCAGC", "TCCTCCGCTTATTGATATGC", 190, 800, "ITS", 335, 480),
    Pair("gITS7-ITS4", "ITS2", "gITS7/ITS4", "GTGARTCATCGARTCTTTG", "TCCTCCGCTTATTGATATGC", 140, 750, "ITS", 280, 420),
    Pair("fITS7-ITS4", "ITS2", "fITS7/ITS4", "GTGARTCATCGAATCTTTG", "TCCTCCGCTTATTGATATGC", 140, 750, "ITS", 280, 420),
    Pair("ITS86F-ITS4", "ITS2", "ITS86F/ITS4", "GTGAATCATCGAATCTTTGAA", "TCCTCCGCTTATTGATATGC", 140, 750, "ITS", 280, 420),
    Pair("5.8SFun-ITS4Fun", "ITS2", "5.8S-Fun/ITS4-Fun", "AACTTTYRRCAAYGGATCWCT", "AGCCTCCGCTTATTGATATGCTTAART", 200, 800, "ITS", 355, 480),
    Pair("ITS3KYO2-ITS4KYO3", "ITS2", "ITS3-KYO2/ITS4-KYO3", "GATGAAGAACGYAGYRAA", "CTBTTVCCKCTTCACTCG", 190, 850, "ITS", 390, 560),
    Pair("ITS1F-ITS4", "ITS", "ITS1F/ITS4", "CTTGGTCATTTAGAGGAAGTAA", "TCCTCCGCTTATTGATATGC", 350, 1500, "ITS", 585, 990))}
CUSTOM = "custom"


def reverse_complement(sequence: str) -> str:
    return sequence.translate(_COMPLEMENT)[::-1]


def primer(text: str) -> str:
    """The letters of a primer as somebody writes them: 5'-…-3', spaces, small letters, U for T, I for any letter."""
    letters = re.sub(r"^5['′’]?-|-3['′’]?$|\s", "", text.strip()).upper().replace("U", "T").replace("I", "N")
    if set(letters) - set(IUPAC) or not 10 <= len(letters) <= 40:
        raise GenusError("This is no primer: {letters}. A primer is written with 10 to 40 letters of DNA", letters=text.strip())
    return letters


def pair(key: str, forward: str = "", reverse: str = "", shortest: int | None = None, longest: int | None = None,
         gene: str = "", region: str = "", at_the_ends: bool = False) -> Pair:
    """A known pair by its key, or one of the user's own; another length of what lies between them if it is given. Of the user's own
    the gene must be known too (the 16S when nothing is said), and of the ITS which of its regions they copy."""
    if key == CUSTOM:
        if not forward or not reverse or not shortest or not longest:
            raise GenusError("Primers of your own need both sequences and the shortest and the longest length between them")
        gene = gene or "16S"
        if gene not in GENES:
            raise ValueError(f"No gene is called {gene}; there are {', '.join(GENES)}")
        if gene == "ITS" and region not in ITS_REGIONS:
            raise GenusError("Primers of your own for the ITS need the region between them: {regions}", regions=list(ITS_REGIONS))
        chosen = Pair(CUSTOM, region if gene == "ITS" else CUSTOM, "", primer(forward), primer(reverse), shortest, longest, gene,
                      at_the_ends=at_the_ends and gene == "ITS")
    elif key in PAIRS:
        if forward or reverse or gene not in ("", PAIRS[key].gene) or region not in ("", PAIRS[key].region):
            raise ValueError(f"The pair {key} has its own sequences; for others choose «{CUSTOM}»")
        chosen = replace(PAIRS[key], shortest=shortest or PAIRS[key].shortest, longest=longest or PAIRS[key].longest)
    else:
        raise ValueError(f"No pair of primers is called {key}; there are {', '.join([*PAIRS, CUSTOM])}")
    if not 50 <= chosen.shortest < chosen.longest <= 2000:
        raise GenusError("The length between the primers is from 50 to 2000 letters, the shortest below the longest")
    return chosen


def linked(first: str, second: str) -> str:
    """cutadapt's linked adapter for a read that begins with `first`: that one must be there, at the very start; the
    other primer is cut off too when the read is long enough to run into it."""
    return f"^{first}...{reverse_complement(second)}"


def start_of(read: str, letters: str, errors: float, latest: int = LATE) -> int | None:
    """How many letters late the primer begins in a read (0: where it should), None when it is not there. Only
    different letters count, not missing ones: this is a look at the reads, cutadapt decides."""
    # cutadapt counts the letters that say something: an N fits anything, and the share of errors is taken of the
    # rest (measured with the pinned cutadapt on the V4 reverse primer, 20 letters with one N: it allows one error,
    # not two). A look that allowed more would promise primers that the step itself does not find.
    allowed = int(errors * (len(letters) - letters.count("N")))
    sets = [IUPAC[letter] for letter in letters]
    for late in range(latest + 1):
        wrong = 0
        for letter, fits in zip(read[late:late + len(sets)], sets):
            if letter not in fits:
                wrong += 1
                if wrong > allowed:
                    break
        else:
            if len(read) >= late + len(sets):
                return late
    return None


def alike(one: str, two: str) -> bool:
    """Two ways of writing nearly the same primer: they have a letter in common at every place."""
    return all(set(IUPAC[first]) & set(IUPAC[second]) for first, second in zip(one, two))


def look(reads: list[tuple[str, str]], chosen: Pair, errors: float) -> dict:
    """What the first letters of some pairs of reads say: the share with the chosen primers where they should be, late,
    or in the other direction (the forward one in R2), and the share for every other known pair among the reads that begin with neither."""
    def starts(some: list[tuple[str, str]], forward: str, reverse: str, latest: int = LATE) -> list[int | None]:
        found = ((start_of(one, forward, errors, latest), start_of(two, reverse, errors, latest)) for one, two in some)
        return [None if None in both else max(both) for both in found]

    def share(count: int) -> float:
        return count / len(reads) if reads else 0.0

    here, turned = starts(reads, chosen.forward, chosen.reverse), starts(reads, chosen.reverse, chosen.forward)
    rest = [mates for mates, *either in zip(reads, here, turned) if 0 not in either]
    if share(len(rest)) < SOME:     # as many reads as any library has without its primers
        rest = []
    return {"pairs": len(reads), "found": share(here.count(0)), "late": share(sum(map(bool, here))), "turned": share(turned.count(0)),
            "others": {key: share(starts(rest, other.forward, other.reverse, 0).count(0)) for key, other in PAIRS.items()
                       if not (alike(other.forward, chosen.forward) and alike(other.reverse, chosen.reverse))}}
