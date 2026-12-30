"""Header checks for the exact audited native FMI ABI, not a format certificate."""

from pathlib import Path
import struct
from metapool.engines.kaiju.registry import EngineError
from metapool.kaiju_pins import INDEX_FORMAT, VERSION

# The letters an index stores, '*' (the end of a protein) first: MetaPool's own, and those of every index that
# `kaiju-makedb` makes, the ones Kaiju publishes among them.
OWN_LETTERS = b"*ACDEFGHIKLMNPQRSTVWYX"     # kaiju-mkbwt -a protein: MetaPool's builder
MAKEDB_LETTERS = b"*ACDEFGHIKLMNPQRSTVWY"   # kaiju-mkbwt -a ACDEFGHIKLMNPQRSTVWY: kaiju-makedb


def fmi_header(path: str | Path, index_format: str) -> dict:
    if index_format != INDEX_FORMAT:
        raise EngineError(f"This builder supports only the audited Kaiju {VERSION} LP64 index")
    with Path(path).open("rb") as stream:
        raw = stream.read(16 + len(OWN_LETTERS))
    if len(raw) < 16:
        raise EngineError("Truncated FMI header")
    length, records, count = struct.unpack_from("<qii", raw)
    letters = raw[16:16 + max(count, 0)]
    if (records < 1 or length <= records or len(letters) != count
            or letters not in (OWN_LETTERS, MAKEDB_LETTERS)):
        raise EngineError("FMI header is not a supported protein index")
    return {"record_count": records, "protein_residues": length - records}


def _whole_file(path: Path, expected: int) -> None:
    size = path.stat().st_size if path.is_file() else 0
    if size != expected:
        raise EngineError(f"{path.name} is not whole: {size:,} bytes instead of {expected:,} (a full disk? "
                          "Kaiju's index programs do not say when a write fails)")


def check_bwt_and_sa(prefix: str | Path, records: int, residues: int, names_bytes: int) -> None:
    """kaiju-mkbwt wrote every byte of PREFIX.bwt and PREFIX.sa. It ignores a write that
    fails and ends with 0, and kaiju-mkfmi goes on with whatever is in memory where the file ends: an index of other
    proteins, without a word. A write that failed leaves the file short, and the sizes follow from the proteins:
    `names_bytes` is the length of all their names."""
    length = residues + records
    _whole_file(Path(str(prefix) + ".bwt"), 16 + len(OWN_LETTERS) + length)
    path = Path(str(prefix) + ".sa")
    with path.open("rb") as stream:
        raw = stream.read(24)
    if len(raw) < 24:
        raise EngineError(f"{path.name} is not whole: {len(raw)} bytes (a full disk?)")
    _, _, exponent, entry = struct.unpack("<qqii", raw)
    if not (0 <= exponent <= 30 and 1 <= entry <= 8):
        raise EngineError(f"{path.name} does not start as kaiju-mkbwt writes it")
    samples = ((length - 1) >> exponent) - ((records - 1) >> exponent)
    _whole_file(path, 52 + records + names_bytes + 12 * records + samples * entry)


def check_fmi(path: str | Path, records: int, residues: int, names_bytes: int) -> None:
    """kaiju-mkfmi wrote every byte of the index (see check_bwt_and_sa): its size and the headers of the
    suffix array and of the FM index where they must lie."""
    path, length, letters = Path(path), residues + records, len(OWN_LETTERS)
    rows1, rows2 = ((length - 1) >> 16) + 2, ((length - 1) >> 8) + 2
    with path.open("rb") as stream:
        stream.seek(16 + letters)
        raw = stream.read(24)
        if len(raw) < 24:
            raise EngineError(f"{path.name} is not whole (a full disk?)")
        sa_length, stored, _, entry = struct.unpack("<qqii", raw)
        if sa_length != length or not 0 <= stored <= length or not 1 <= entry <= 8:
            raise EngineError(f"{path.name} does not hold the index of its proteins")
        start = 16 + letters + 52 + records + names_bytes + 12 * records + stored * entry
        _whole_file(path, start + 20 + length + (rows1 * 8 + rows2 * 2) * letters + (letters + 1) * 4)
        stream.seek(start)
        if stream.read(20) != struct.pack("<iqii", letters, length, rows1, rows2):
            raise EngineError(f"{path.name} does not hold the FM index of its proteins")


def kaiju_end_of_bwt_error(bwt_length: int) -> bool:
    """Kaiju 1.10.3 counts letters wrongly at the end of a BWT of this length (docs/kaiju_last_letter_bug.md). The last index2 checkpoint then lies on a 2^16 boundary, and
    fmi_chpt_value_with_dir (bwt/fmicommon.h) reads index1[N1-1], the row of the letter starts,
    as if it held counts. The interval of the last letter of the alphabet (Y) does not extend,
    and a match that ends on Y gets length 1. In the first 2^16 block the counts that go missing
    are zero. About one length in 508. The BWT length is the letters plus one separator per
    protein (fmi_header: protein_residues + record_count).

    L = 512 as well. alloc_FMI_common (bwt/fmicommon.h) takes one index2
    row off when N1 << ex2 == L, where N2 << ex2 was meant, so at L = 512 the index holds two rows
    and a count near the end reads a third that does not exist. No other L has N1 << 8 == L."""
    return bwt_length == 512 or (bwt_length > 65536 and (bwt_length % 65536 >= 65408
                                                         or bwt_length % 65536 == 0))


KAIJU_END_OF_BWT_RULE = "L = 512, or L > 65536 and (L mod 65536 >= 65408 or L mod 65536 = 0)"


def bwt_length(record_count: int, protein_residues: int) -> int:
    """The BWT length of a Kaiju index of these proteins: the letters plus one separator per protein."""
    return protein_residues + record_count


# kaiju-mkfmi shows how far it is ten times and divides by a tenth of the BWT length (bwt/fmicommon.h, makeIndex_common):
# with a shorter one it divides by zero and ends without a word.
SHORTEST_BWT = 10


def end_of_bwt_report(parts: list[dict]) -> dict:
    """What the database description (database.json) says of the rule above: each part's L, the parts in
    the window (none in a database MetaPool admits) and the L of one whole index of all these proteins. When
    that whole index is in the window, plain Kaiju on it is not a correct reference for these parts."""
    lengths = {part["id"]: bwt_length(part["record_count"], part["protein_residues"]) for part in parts}
    whole = bwt_length(sum(part["record_count"] for part in parts), sum(part["protein_residues"] for part in parts))
    return {"rule": KAIJU_END_OF_BWT_RULE, "kaiju_version": VERSION, "part_bwt_lengths": lengths,
            "parts_in_window": [part for part, length in lengths.items() if kaiju_end_of_bwt_error(length)],
            "whole_index_bwt_length": whole, "whole_index_in_window": kaiju_end_of_bwt_error(whole)}


def end_of_bwt_refusal(part_id: str, length: int) -> str:
    """The message that refuses a part whose L is in the window (admission, the split)."""
    return (f"Database part {part_id} has a Kaiju index of BWT length {length:,} (L mod 65536 = {length % 65536:,}), "
            f"where Kaiju {VERSION} counts the last letter of the alphabet wrongly (docs/kaiju_last_letter_bug.md): "
            "MEM and Greedy answers on this part would be wrong. Check the database with scripts/check_last_letter.py "
            "and build it again with this version, whose builder never makes such a part")
