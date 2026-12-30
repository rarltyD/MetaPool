"""Proteins of GenBank flat files, by the rules of Kaiju 1.10.3's kaiju-gbk2faa.pl.

kaiju-makedb builds its viruses (and plasmids, fungi) databases from every
/translation of the RefSeq genome files: the protein is named
protein_id_taxid after the last /protein_id and /db_xref="taxon:N" seen, B and
Z become D and E, and only the 20 amino acids are kept (any case). The
functions here follow the Perl script line by line; tests/runtime/
check_viruses.py compares them with the unchanged script on a whole release.
"""
from __future__ import annotations

from pathlib import Path
import re
from typing import Iterable, Iterator

_TAXON = re.compile(rb'/db_xref="taxon:(\d+)"')
_PROTEIN = re.compile(rb'/protein_id="([^"]+)"')
_WHOLE = re.compile(rb'\s+/translation="([^"]+)"')
_START = re.compile(rb'\s+/translation="([^"]+)$')
_KEEP = b"ARNDCQEGHILKMFPSTWYVarndcqeghilkmfpstwyv"
_DROP = bytes(byte for byte in range(256) if byte not in _KEEP)
_BZ = bytes.maketrans(b"BZ", b"DE")


def amino_letters(text: bytes) -> bytes:
    """tr/BZ/DE/; s/[^ARNDCQEGHILKMFPSTWYV]//gi"""
    # Two steps: bytes.translate(table, delete) deletes first, and B/Z would be lost.
    return text.translate(_BZ).translate(None, _DROP)


def gbk_proteins(lines: Iterable[bytes]) -> Iterator[tuple[bytes | None, bytes | None, bytes]]:
    """(protein_id, taxid, letters) of every /translation. protein_id or taxid is
    None when the file names none before the translation (the Perl script dies
    without a taxon and prints an empty name without a protein_id): the caller
    refuses such a record."""
    taxid = protein = None
    opened = None  # (protein_id, taxid, [letters]) of a translation still open
    for line in lines:
        line = line.rstrip(b"\n")
        found = _TAXON.search(line)
        if found:
            taxid = found[1]
            continue
        found = _PROTEIN.search(line)
        if found:
            protein = found[1]
            continue
        found = _WHOLE.search(line)
        if found:
            yield protein, taxid, amino_letters(found[1])
            continue
        found = _START.search(line)
        if found:
            if opened is not None:  # the script would go on printing under the new name
                yield opened[0], opened[1], b"".join(opened[2])
            opened = (protein, taxid, [amino_letters(found[1])])
            continue
        if opened is not None:
            opened[2].append(amino_letters(line))
            if b'"' in line:
                yield opened[0], opened[1], b"".join(opened[2])
                opened = None
    if opened is not None:
        yield opened[0], opened[1], b"".join(opened[2])


def merged_taxa(path: str | Path) -> dict[bytes, bytes]:
    """old taxon ID -> new one (merged.dmp), as the Perl line of kaiju-makedb:
    split(/[\\|\\s]+/), field 0 -> field 1."""
    merged = {}
    with Path(path).open("rb") as stream:
        for line in stream:
            fields = re.split(rb"[\|\s]+", line)
            if len(fields) > 1 and fields[0]:
                merged[fields[0]] = fields[1]
    return merged
