"""Read one volume of an NCBI protein BLAST database (format v5) directly.

blastdbcmd refuses to open a single nr volume without the shared 101 GB
nr.pdb (LMDB accession index) from nr.000, although dumping every sequence
only needs the volume's own files:
  .pin  index: header, then offsets of every header and sequence
  .phr  deflines: ASN.1 BER Blast-def-line-set per sequence
  .psq  sequences: NCBIstdaa, one byte per residue, NUL between sequences

The output is meant to equal `blastdbcmd -entry all -outfmt %f -ctrl_a` byte
for byte (the old nr.gz format that kaiju-convertNR reads); that is checked on
official databases with check_blastdb_volume.py.

    python3 blastdb_volume.py /path/nr.001 > nr.001.fa
"""
from __future__ import annotations

import mmap
from pathlib import Path
import struct
import sys

STDAA = b"-ABCDEFGHIKLMNPQRSTVWXYZU*OJ"
DECODE = bytes(STDAA[i] if i < len(STDAA) else ord("?") for i in range(256))


class FormatError(ValueError):
    pass


def _ber(data: bytes, pos: int):
    """One BER element: (tag_class, constructed, number, start, end, next)."""
    first = data[pos]
    pos += 1
    tag_class, constructed, number = first >> 6, bool(first & 0x20), first & 0x1F
    if number == 0x1F:
        number = 0
        while True:
            byte = data[pos]
            pos += 1
            number = (number << 7) | (byte & 0x7F)
            if not byte & 0x80:
                break
    length = data[pos]
    pos += 1
    if length == 0x80:  # indefinite: children until 00 00
        if not constructed:
            raise FormatError("indefinite length on a primitive element")
        start = end = pos
        while data[end] != 0 or data[end + 1] != 0:
            end = _ber(data, end)[5]
        return tag_class, constructed, number, start, end, end + 2
    if length & 0x80:
        count, length = length & 0x7F, 0
        for _ in range(count):
            length = (length << 8) | data[pos]
            pos += 1
    return tag_class, constructed, number, pos, pos + length, pos + length


def _children(data: bytes, start: int, end: int):
    pos = start
    while pos < end:
        element = _ber(data, pos)
        yield element
        pos = element[5]


def _only(data, start, end):
    """The single element inside an explicit context tag."""
    elements = list(_children(data, start, end))
    if len(elements) != 1:
        raise FormatError("expected one element inside a tag")
    return elements[0]


def _integer(data, element) -> int:
    return int.from_bytes(data[element[3]:element[4]], "big", signed=True)


def _string(data, element) -> bytes:
    return data[element[3]:element[4]]


def _textseq(data, element) -> dict:
    fields = {}
    for tag in _children(data, element[3], element[4]):
        value = _only(data, tag[3], tag[4])
        fields[tag[2]] = _integer(data, value) if tag[2] == 3 else _string(data, value)
    return fields


def _seqid(data, element) -> tuple[int, dict]:
    """Seq-id CHOICE: (choice number, decoded fields)."""
    choice = _only(data, element[3], element[4])  # alternatives are explicit context tags
    number = element[2]
    if number in (4, 5, 6, 7, 9, 12, 13, 15, 16, 17, 18, 19):  # Textseq-id
        return number, _textseq(data, choice)
    if number == 14:  # PDB-seq-id
        fields = {}
        for tag in _children(data, choice[3], choice[4]):
            value = _only(data, tag[3], tag[4])
            fields[tag[2]] = _integer(data, value) if tag[2] == 1 else (
                _string(data, value) if tag[2] in (0, 3) else None)
        return number, fields
    if number == 11:  # gi INTEGER
        return number, {"gi": _integer(data, choice)}
    if number == 0:  # local Object-id CHOICE: id [0] INTEGER or str [1] VisibleString
        value = _only(data, choice[3], choice[4])
        return number, {"local": _integer(data, value) if choice[2] == 0 else _string(data, value)}
    return number, {"raw": data[element[3]:element[4]]}


def seqid_text(number: int, fields: dict) -> bytes | None:
    """The identifier blastdbcmd prints for one Seq-id (accession.version style)."""
    if number == 14:  # PDB-seq-id: mol [0], chain [1] (old, a character code), chain-id [3]
        mol, chain = fields.get(0, b""), fields.get(3)
        if chain is None and fields.get(1) is not None:
            chain = bytes([fields[1]])
        return mol + (b"_" + chain if chain is not None else b"")
    if 1 in fields:  # Textseq-id: accession [1], version [3]
        accession = fields[1]
        version = fields.get(3)
        return accession + (b"." + str(version).encode() if version else b"")
    if number == 0:
        local = fields["local"]
        return b"lcl|" + (str(local).encode() if isinstance(local, int) else local)
    return None


def deflines(data: bytes) -> list[tuple[list[tuple[int, dict]], bytes]]:
    """Blast-def-line-set → [(seqids, title)]."""
    top = _ber(data, 0)
    result = []
    for line in _children(data, top[3], top[4]):
        title, ids = b"", []
        for field in _children(data, line[3], line[4]):
            if field[2] == 0:
                title = _string(data, _only(data, field[3], field[4]))
            elif field[2] == 1:
                sequence = _only(data, field[3], field[4])
                ids = [_seqid(data, item) for item in _children(data, sequence[3], sequence[4])]
        result.append((ids, title))
    return result


PREFIX = {4: b"gb", 5: b"emb", 6: b"pir", 7: b"sp", 9: b"ref", 12: b"dbj", 13: b"prf",
          15: b"tpg", 16: b"tpe", 17: b"tpd", 18: b"gpp", 19: b"nat"}


def best_id(ids) -> bytes:
    for number, fields in ids:
        if number != 11:
            text = seqid_text(number, fields)
            if text:
                return text
    # Name-only ids (e.g. PRF "1906335A") have no accession.version, so they can
    # never match prot.accession2taxid; kaiju-convertNR ignores them either way.
    for number, fields in ids:
        if number in PREFIX and fields.get(0):
            return PREFIX[number] + b"||" + fields[0]
    for number, fields in ids:
        if "raw" in fields:
            return other_id(number, fields["raw"])
    for number, fields in ids:
        if number == 11:
            return b"gi|" + str(fields["gi"]).encode()
    raise FormatError("defline without a printable Seq-id")


OTHER = {1: b"bbs", 2: b"bbm", 3: b"gim", 8: b"pat", 10: b"gnl"}


def other_id(number: int, raw: bytes) -> bytes:
    """A stand-in for a Seq-id that is not an accession (general, patent, backbone
    numbers), used only when a defline has no accession, PDB or name at all.

    Not blastdbcmd's text for it (never compared: SwissProt and PDB have none),
    but it always holds '|', so it can never equal an accession.version of
    prot.accession2taxid: kaiju-convertNR finds no taxon for it, exactly as for
    blastdbcmd's own 'gnl|...' or 'pat|...'. Without it one such defline would
    stop the dump of a whole volume."""
    text = bytes(byte for byte in raw if 33 <= byte <= 126 and byte != 124)
    return OTHER.get(number, b"unk%d" % number) + b"|" + (text or b"id")


class Volume:
    def __init__(self, prefix: str | Path):
        prefix = str(prefix)
        self.files = {}
        for suffix in ("pin", "phr", "psq"):
            stream = open(prefix + "." + suffix, "rb")
            self.files[suffix] = mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ)
            stream.close()
        pin = self.files["pin"]
        version, dbtype = struct.unpack_from(">ii", pin, 0)
        if version != 5 or dbtype != 1:
            raise FormatError(f"expected protein BLAST database v5, got version {version}, type {dbtype}")
        pos = 12  # version, type, volume number
        for _ in range(3):  # title, LMDB name, date
            (length,) = struct.unpack_from(">i", pin, pos)
            pos += 4 + length
        (self.count,) = struct.unpack_from(">i", pin, pos)
        pos += 4 + 8 + 4  # count, total residues (little-endian u64), max length
        self.headers = struct.unpack_from(f">{self.count + 1}I", pin, pos)
        pos += 4 * (self.count + 1)
        self.sequences = struct.unpack_from(f">{self.count + 1}I", pin, pos)

    def record(self, oid: int) -> tuple[list, bytes]:
        header = self.files["phr"][self.headers[oid]:self.headers[oid + 1]]
        start, end = self.sequences[oid], self.sequences[oid + 1] - 1  # NUL separator
        # A `.psq` cut short (a copy that broke off) ends a slice early, and the protein would be the letters
        # that are there - shorter than the volume says, with nothing said about it.
        letters = self.files["psq"]
        if not 0 <= start <= end < len(letters) or letters[end] != 0:
            raise FormatError(f"the letters of record {oid} are not in this volume's .psq "
                              f"({start}..{end} of {len(letters)} bytes): the file is cut short or damaged")
        return deflines(header), letters[start:end].translate(DECODE)

    def fasta(self, oid: int, line_length: int = 80) -> bytes:
        lines, sequence = self.record(oid)
        title = b"\x01".join(best_id(ids) + (b" " + text if text else b"") for ids, text in lines)
        body = b"\n".join(sequence[i:i + line_length] for i in range(0, len(sequence), line_length))
        return b">" + title + b"\n" + body + b"\n"


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    volume = Volume(sys.argv[1])
    out = sys.stdout.buffer
    for oid in range(volume.count):
        out.write(volume.fasta(oid))
    return 0


if __name__ == "__main__":
    sys.exit(main())
