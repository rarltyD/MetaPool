"""Primers of the 16S gene: the pairs in common use, and what the first letters of the reads say about them.

An analysis has one pair. The letters between its primers are what is analysed, so a pair also says how long they may
be; the same letters are cut out of the reference (reference.py), under the name of the region.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import re

from metapool.genus.words import GenusError

IUPAC = {"A": "A", "C": "C", "G": "G", "T": "T", "R": "AG", "Y": "CT", "S": "CG", "W": "AT", "K": "GT", "M": "AC",
         "B": "CGT", "D": "AGT", "H": "ACT", "V": "ACG", "N": "ACGT"}
_COMPLEMENT = str.maketrans("ACGTRYSWKMBDHVN", "TGCAYRSWMKVHDBN")
LATE = 12  # a primer that begins up to this many letters late is told from one that is not there


@dataclass(frozen=True)
class Pair:
    key: str
    region: str    # the part of the gene; a reference is cut once for all pairs of a region
    names: str
    forward: str
    reverse: str
    shortest: int  # letters between the primers
    longest: int

    @property
    def expected(self) -> int:
        return (self.shortest + self.longest) // 2


# The letters: docs/amplicon_review.md, section 1.1. The lengths are those of SILVA 144 between these primers.
PAIRS = {pair.key: pair for pair in (
    Pair("V3-V4", "V3-V4", "341F/805R", "CCTACGGGNGGCWGCAG", "GACTACHVGGGTATCTAATCC", 350, 480),
    Pair("V4", "V4", "515F/806R", "GTGYCAGCMGCCGCGGTAA", "GGACTACNVGGGTWTCTAAT", 200, 300),
    Pair("V4-2011", "V4", "515F/806R (2011)", "GTGCCAGCMGCCGCGGTAA", "GGACTACHVGGGTWTCTAAT", 200, 300),
    Pair("V1-V2", "V1-V2", "27F/338R", "AGAGTTTGATCMTGGCTCAG", "TGCTGCCTCCCGTAGGAGT", 230, 400),
    Pair("V4-V5", "V4-V5", "515F/926R", "GTGYCAGCMGCCGCGGTAA", "CCGYCAATTYMTTTRAGTTT", 320, 430),
    Pair("V5-V7", "V5-V7", "799F/1193R", "AACMGGATTAGATACCCKG", "ACGTCATCCCCACCTTCC", 330, 440))}
CUSTOM = "custom"


def reverse_complement(sequence: str) -> str:
    return sequence.translate(_COMPLEMENT)[::-1]


def primer(text: str) -> str:
    """The letters of a primer as somebody writes them: 5'-…-3', spaces, small letters, U for T, I for any letter."""
    letters = re.sub(r"^5['′’]?-|-3['′’]?$|\s", "", text.strip()).upper().replace("U", "T").replace("I", "N")
    if set(letters) - set(IUPAC) or not 10 <= len(letters) <= 40:
        raise GenusError("This is no primer: {letters}. A primer is written with 10 to 40 letters of DNA", letters=text.strip())
    return letters


def pair(key: str, forward: str = "", reverse: str = "", shortest: int | None = None,
         longest: int | None = None) -> Pair:
    """A known pair by its key, or one of the user's own; another length of what lies between them if it is given."""
    if key == CUSTOM:
        if not forward or not reverse or not shortest or not longest:
            raise GenusError("Primers of your own need both sequences and the shortest and the longest length between them")
        chosen = Pair(CUSTOM, CUSTOM, "", primer(forward), primer(reverse), shortest, longest)
    elif key in PAIRS:
        if forward or reverse:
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


def start_of(read: str, letters: str, errors: float) -> int | None:
    """How many letters late the primer begins in a read (0: where it should), None when it is not there. Only
    different letters count, not missing ones: this is a look at the reads, cutadapt decides."""
    # cutadapt counts the letters that say something: an N fits anything, and the share of errors is taken of the
    # rest (measured with the pinned cutadapt on the V4 reverse primer, 20 letters with one N: it allows one error,
    # not two). A look that allowed more would promise primers that the step itself does not find.
    allowed = int(errors * (len(letters) - letters.count("N")))
    sets = [IUPAC[letter] for letter in letters]
    for late in range(LATE + 1):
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


def look(reads: list[tuple[str, str]], chosen: Pair, errors: float) -> dict:
    """What the first letters of some pairs of reads say: the share with the chosen primers where they should be, late,
    or in the other direction (the forward one in R2), and the share for every other known pair."""
    def share(forward: str, reverse: str, late: bool = False) -> float:
        found = 0
        for one, two in reads:
            starts = start_of(one, forward, errors), start_of(two, reverse, errors)
            found += None not in starts and (max(starts) > 0) == late
        return found / len(reads) if reads else 0.0

    return {"pairs": len(reads), "found": share(chosen.forward, chosen.reverse),
            "late": share(chosen.forward, chosen.reverse, late=True),
            "turned": share(chosen.reverse, chosen.forward),
            "others": {key: share(other.forward, other.reverse) for key, other in PAIRS.items() if key != chosen.key}}
