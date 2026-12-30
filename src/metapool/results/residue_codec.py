"""Residues packed three per 13 bits (packed proteins v2).

The 20 canonical amino acids get codes 0..19 in ASCII order (ACDEFGHIKLMNPQRSTVWY),
so comparing codes letter by letter orders suffixes exactly like comparing the
upper-case bytes (Greedy and MEM v2 order tails that way). A part's residue
stream (its records concatenated, as in <part>.seq) is cut into groups of three
letters; group g has the value c0*400 + c1*20 + c2 (< 8000 < 2**13) and takes
bits 13g..13g+12 of a little-endian bit stream (bit b of byte k is stream bit
8k+b). The last group is completed with code 0; the file ends with PADDING zero
bytes so a native reader may load 4 bytes at any group. Size of N letters:
encoded_size(N). Eight groups (24 letters) fill exactly 13 bytes.

Bulk encoding and decoding work on whole 24-letter chunks with big-integer
lane arithmetic (C speed, no NumPy in the runtime); reading a few letters
decodes only the chunks that hold them.
"""
from __future__ import annotations

from functools import lru_cache

ENCODING = "aa20-3in13-v1"
ALPHABET = b"ACDEFGHIKLMNPQRSTVWY"
CHUNK_LETTERS, CHUNK_BYTES, PADDING = 24, 13, 8
_TO_CODE = bytes.maketrans(ALPHABET, bytes(range(20)))
_FROM_CODE = ALPHABET + b"?" * 236
# Work in pieces of 8192 chunks (~192 K letters): big-integer lane arithmetic
# is fastest while its numbers stay in the CPU caches, and the masks repeat.
_STEP_LETTERS = CHUNK_LETTERS * 8192
_STEP_BYTES = CHUNK_BYTES * 8192


def encoded_size(letters: int) -> int:
    return (13 * ((letters + 2) // 3) + 7) // 8 + PADDING


@lru_cache(maxsize=64)
def _mask(width: int, low: int, high: int, size: int) -> int:
    """Bits low..high-1 of every width-bit lane of a size-byte integer."""
    lane = ((1 << high) - (1 << low)).to_bytes(width // 8, "little")
    return int.from_bytes(lane * (size // (width // 8)), "little")


def encode_chunks(letters: bytes) -> bytes:
    """Whole 24-letter chunks of upper-case canonical residues -> 13 bytes each."""
    if len(letters) % CHUNK_LETTERS:
        raise ValueError("Residue chunks must hold a multiple of 24 letters")
    if letters.translate(None, ALPHABET):
        raise ValueError("Packed residues accept only the 20 canonical amino acids in upper case")
    codes = letters.translate(_TO_CODE)
    return b"".join(_encode(codes[first:first + _STEP_LETTERS]) for first in range(0, len(codes), _STEP_LETTERS))


def _encode(codes: bytes) -> bytes:
    size = 2 * (len(codes) // 3)  # one 16-bit lane per group
    lanes = bytearray(size)

    def spread(first: int) -> int:
        lanes[0::2] = codes[first::3]
        return int.from_bytes(lanes, "little")

    value = spread(0) * 400 + spread(1) * 20 + spread(2)  # lanes stay < 8000: no carry between lanes
    value = (value & _mask(32, 0, 16, size)) | ((value & _mask(32, 16, 32, size)) >> 3)
    value = (value & _mask(64, 0, 32, size)) | ((value & _mask(64, 32, 64, size)) >> 6)
    value = (value & _mask(128, 0, 64, size)) | ((value & _mask(128, 64, 128, size)) >> 12)
    wide = value.to_bytes(size, "little")
    out = bytearray(size * CHUNK_BYTES // 16)
    for byte in range(CHUNK_BYTES):
        out[byte::CHUNK_BYTES] = wide[byte::16]
    return bytes(out)


def decode_chunks(data: bytes) -> bytes:
    """13-byte chunks -> 24 letters each (encode_chunks reversed).

    The three codes of each group come from lane arithmetic too: in 32-bit lanes
    v // 400 == (v * 5243) >> 21 for every v < 8192 and r // 20 == (r * 3277) >> 16
    for every r < 400 (checked for all values by the unit tests)."""
    if len(data) % CHUNK_BYTES:
        raise ValueError("Packed residue chunks must hold a multiple of 13 bytes")
    if not data:
        return b""
    out = bytearray(3 * 8 * (len(data) // CHUNK_BYTES))
    for first in range(0, len(data), _STEP_BYTES):
        piece = data[first:first + _STEP_BYTES]
        out[first // CHUNK_BYTES * CHUNK_LETTERS:(first + len(piece)) // CHUNK_BYTES * CHUNK_LETTERS] = _decode(piece)
    letters = bytes(out).translate(_FROM_CODE)
    if b"?" in letters:
        raise ValueError("Packed residues are damaged (a group value of 8000 or more)")
    return letters


def _decode(data: bytes) -> bytes:
    """Codes 0..31 of whole chunks (letters come from the caller's translate)."""
    size = 16 * (len(data) // CHUNK_BYTES)
    wide = bytearray(size)
    for byte in range(CHUNK_BYTES):
        wide[byte::16] = data[byte::CHUNK_BYTES]
    value = int.from_bytes(wide, "little")
    value = (value & _mask(128, 0, 52, size)) | ((value & _mask(128, 52, 104, size)) << 12)
    value = (value & _mask(64, 0, 26, size)) | ((value & _mask(64, 26, 52, size)) << 6)
    value = (value & _mask(32, 0, 13, size)) | ((value & _mask(32, 13, 26, size)) << 3)
    groups = value.to_bytes(size, "little")
    lanes = bytearray(2 * size)  # one 32-bit lane per group
    lanes[0::4], lanes[1::4] = groups[0::2], groups[1::2]
    value, low = int.from_bytes(lanes, "little"), _mask(32, 0, 5, 2 * size)
    first = ((value * 5243) >> 21) & low
    rest = value - first * 400
    second = ((rest * 3277) >> 16) & low
    third = rest - second * 20
    codes = bytearray(3 * (size // 2))
    for index, lane in enumerate((first, second, third)):
        codes[index::3] = lane.to_bytes(2 * size, "little")[0::4]
    return bytes(codes)


class Encoder:
    """Streams residues of one part into its packed file (any block sizes)."""

    def __init__(self, stream):
        self.stream, self.carry, self.letters, self.closed = stream, b"", 0, False

    def write(self, letters: bytes) -> None:
        if self.closed:
            raise ValueError("Packed residues already closed")
        data = self.carry + bytes(letters)
        cut = len(data) - len(data) % CHUNK_LETTERS
        if cut:
            self.stream.write(encode_chunks(data[:cut]))
        self.carry = data[cut:]
        self.letters += len(letters)

    def close(self) -> int:
        """Writes the last group(s) and the padding once; returns the letter count."""
        if self.closed:
            return self.letters
        self.closed = True
        if self.carry:
            groups = (len(self.carry) + 2) // 3
            fill = -len(self.carry) % CHUNK_LETTERS
            self.stream.write(encode_chunks(self.carry + b"A" * fill)[:(13 * groups + 7) // 8])
            self.carry = b""
        self.stream.write(bytes(PADDING))
        return self.letters


def encode(letters: bytes) -> bytes:
    """The whole packed file of a residue stream."""
    class _Sink(list):
        write = list.append
    sink = _Sink()
    encoder = Encoder(sink)
    encoder.write(letters)
    encoder.close()
    return b"".join(sink)


def read_letters(data, start: int, end: int) -> bytes:
    """Letters start..end-1 of a packed stream (bytes or mmap); the caller bounds
    them by the part's letter count."""
    if start < 0 or end < start:
        raise ValueError("Letter range outside the packed residues")
    if start == end:
        return b""
    first, last = start // CHUNK_LETTERS, (end + CHUNK_LETTERS - 1) // CHUNK_LETTERS
    raw = bytes(data[CHUNK_BYTES * first:CHUNK_BYTES * last])
    raw += bytes(CHUNK_BYTES * (last - first) - len(raw))
    offset = CHUNK_LETTERS * first
    return decode_chunks(raw)[start - offset:end - offset]


class PackedLetters:
    """A packed residue file read like the plain one: letters[a:b] -> bytes."""

    def __init__(self, data, letters: int):
        if len(data) != encoded_size(letters):
            raise ValueError("Packed residue file size differs from its letter count")
        self.data, self.letters = data, letters

    def __len__(self) -> int:
        return self.letters

    def __getitem__(self, item) -> bytes:
        if not isinstance(item, slice) or item.step not in (None, 1):
            raise TypeError("Packed residues support only contiguous slices")
        start, stop, _ = item.indices(self.letters)
        return read_letters(self.data, start, max(start, stop))


class SequentialReader:
    """Slices of a residue file taken in increasing order (whole parts written
    again as FASTA): decoded a block at a time instead of chunk by chunk."""
    BLOCK_LETTERS = CHUNK_LETTERS << 18  # ~6.3 M letters, ~3.4 MB packed

    def __init__(self, letters):
        self.source, self.buffer, self.base = letters, b"", 0

    def __call__(self, start: int, end: int) -> bytes:
        source = self.source
        if not 0 <= start <= end <= len(source):        # a damaged offset: never memory for letters that are not there
            raise ValueError("Letter range outside the packed residues")
        if not isinstance(source, PackedLetters):
            return source[start:end]
        if start < self.base or end > self.base + len(self.buffer):
            first = start - start % CHUNK_LETTERS
            last = min(max(end, first + self.BLOCK_LETTERS), max(end, source.letters))
            self.buffer, self.base = read_letters(source.data, first, last), first
        return self.buffer[start - self.base:end - self.base]
