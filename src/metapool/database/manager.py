"""Offline, immutable packages of whole prepared Kaiju protein records.

This module prepares packages; it does not certify partitioned classification.
No reference download, taxonomy inference or automatic update takes place.
"""

import argparse
from array import array
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import heapq
import itertools
import json
from pathlib import Path
import re
import shutil
import sys
import threading
import time
from typing import Callable, Iterator

from metapool.kaiju_pins import VERSION as KAIJU_VERSION
from metapool.engines.kaiju.registry import EngineError, EnginePin, sha256_file, contained_path
from metapool.results.taxonomy import Taxonomy
from metapool.platform.process import ProcessRunner, ProcessCancelled
from metapool.core.files import staging_directory, publish_directory
from metapool.database.methods import write as write_methods
from .catalog import DatabaseCatalog
from .format import end_of_bwt_report, kaiju_end_of_bwt_error

_BLANKS = b" \t\r\n"  # allowed inside prepared sequence lines besides ASCII letters


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value):   # as the window has it
        raise ValueError("Package ID must contain letters, digits, dot, dash or underscore, 128 at most")
    return value


def database_id(text: str) -> str:
    """--db-id of the builders, for argparse. A wrong one is refused before the work: the builder of nr_euk would come
    to it after a download of hundreds of GB, and its --work folder keeps the name it was begun with."""
    try:
        return _identifier(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is no database ID: Latin letters, digits, dots, dashes and underscores, "
                                         "with a letter or a digit first, 128 at most") from None


def prepared_records(path: str | Path) -> Iterator[tuple[bytes, str, int, int]]:
    """Yield raw whole records. Strict prepared input avoids silent normalization.

    Duplicate headers/sequences are deliberately retained, indexed by ordinal.
    A single protein record is held in memory; the full FASTA is never loaded.
    Headers use Kaiju's accession_taxid convention and its 255-byte SA limit.
    """
    raw = bytearray()
    header = None
    residues = 0

    def finish():
        if residues == 0:
            raise ValueError(f"Empty protein record {header}")
        taxid = int(header.rsplit("_", 1)[1])
        if taxid < 1:
            raise ValueError(f"Invalid taxid in prepared protein {header}")
        return bytes(raw), header, taxid, residues

    with Path(path).open("rb") as stream:
        for number, line in enumerate(stream, 1):
            if not line.endswith(b"\n"):
                raise ValueError(f"Prepared FASTA requires a final newline (line {number})")
            if line.startswith(b">"):
                if header is not None:
                    yield finish()
                header_bytes = line[1:].rstrip(b"\r\n")
                if not header_bytes or header_bytes[0] in b" \t" or any(c < 32 and c != 9 or c == 127 for c in header_bytes):
                    raise ValueError("Prepared FASTA header contains a leading blank or control character")
                token = re.split(rb"[ \t]", header_bytes, maxsplit=1)[0]
                try:
                    header = token.decode("ascii")
                except UnicodeDecodeError as error:
                    raise ValueError("Prepared protein identifiers must be ASCII") from error
                if len(token) > 255 or not re.fullmatch(r"[^\s]+_[0-9]+", header):
                    raise ValueError("Prepared protein IDs require accession_taxid, at most 255 bytes")
                if any(byte > 127 or byte == 0 for byte in line):
                    raise ValueError("Prepared FASTA headers must be ASCII without NUL")
                raw = bytearray(line)
                residues = 0
            else:
                if header is None:
                    raise ValueError("Prepared FASTA must start with a protein header")
                # -a protein translates ASCII letters, including unknown letters,
                # through upstream's alphabet. Keep their case/content unchanged.
                # Whole-line bytes operations (C speed; databases reach 10^11 letters).
                letters = line.translate(None, _BLANKS)
                if letters and not (letters.isascii() and letters.isalpha()):
                    raise ValueError(f"Prepared protein sequence has unsupported characters, line {number}")
                residues += len(letters)
                raw.extend(line)
        if header is not None:
            yield finish()


def packed_records(package: str | Path) -> Iterator[tuple[int, str, str, int, bytes]]:
    """(global ordinal, part ID, token, taxid, residues) of a package's own packed
    proteins in global ordinal order, after checking every pinned pack file."""
    from metapool.results.packed_reference import PackedReference
    from metapool.results.mem_replay import ReplayLimits
    root = Path(package).resolve()
    manifest = json.loads((root / "database.json").read_text(encoding="utf-8"))
    pin = manifest["protein_pack"]
    path = contained_path(root, pin["path"])
    parts = tuple(part["id"] for part in manifest["parts"])
    reference = PackedReference(path, pin["sha256"], parts,
                                json.loads(path.read_text(encoding="utf-8"))["records"], ReplayLimits())
    reference.verify()
    for part, metadata in zip(parts, manifest["parts"]):
        if reference.part_counts(part) != (metadata["record_count"], metadata["protein_residues"]):
            raise ValueError(f"Packed proteins of {part} differ from the database part counts")
    rows = heapq.merge(*[[(reference.record(part, local)[0], part, local)
                          for local in range(reference.part_counts(part)[0])] for part in parts])
    for ordinal, part, local in rows:
        _, token, _, taxid = reference.record(part, local)
        yield ordinal, part, token, taxid, reference.text(part, local, 0)


def verify_protein_pack(package: str | Path, prepared_fasta: str | Path) -> dict:
    """Independent check of a packed package against its prepared source: every
    record once, in the original order, with its token, taxid and residues (upper
    case; the raw record bytes are not kept in this layout)."""
    sentinel = object()
    count = residues_total = 0
    for count, (packed, source) in enumerate(itertools.zip_longest(
            packed_records(package), prepared_records(prepared_fasta), fillvalue=sentinel), 1):
        if packed is sentinel or source is sentinel:
            raise ValueError("Packed proteins omit or repeat a prepared record")
        ordinal, _, token, taxid, residues = packed
        raw, header, source_taxid, length = source
        if (ordinal != count or token != header or taxid != source_taxid or len(residues) != length
                or residues != raw[raw.index(b"\n") + 1:].translate(None, _BLANKS).upper()):
            raise ValueError(f"Packed record {count} differs from the prepared source")
        residues_total += length
    return {"records": count, "residues": residues_total}


def _ledger_row(ordinal: int, part_id: str, header: str, taxid: int, residues: int, raw: bytes) -> str:
    return json.dumps({"ordinal": ordinal, "part_id": part_id, "header": header, "taxid": taxid,
                       "residues": residues, "record_sha256": hashlib.sha256(raw).hexdigest()}) + "\n"


PARTITION_V1 = "whole-record-smallest-residue-total-v1"
# v1, except that a record never makes a part's Kaiju BWT length land in the window of
# format.kaiju_end_of_bwt_error (used only when v1 leaves a part there; split_prepared)
PARTITION_V2 = "whole-record-smallest-residue-total-outside-kaiju-end-of-bwt-v2"


def _choose_part(residues: list, records: list, length: int, rule: str) -> int:
    """The part a record of length letters goes to.

    v1: the smallest residue total (the lowest number on a tie). v2: the same among the parts whose BWT
    length after taking it (their letters and records, the record's letters and its separator) is outside
    the window; the v1 part when none is. A part's final length is its length right after its last record,
    so with v2 no part ends in the window unless that fallback was taken at a part's last record."""
    first = residues.index(min(residues))
    if rule == PARTITION_V1 or not kaiju_end_of_bwt_error(residues[first] + records[first] + length + 1):
        return first
    if rule != PARTITION_V2:
        raise ValueError("Unknown partition rule: " + str(rule))
    allowed = [i for i in range(len(residues))
               if not kaiju_end_of_bwt_error(residues[i] + records[i] + length + 1)]
    return min(allowed, key=lambda i: (residues[i], i)) if allowed else first


def _smallest_part(totals: list, residues: int, rule: str = PARTITION_V1) -> int:
    """_choose_part over the split's totals (dicts of protein_residues and record_count)."""
    return _choose_part([part["protein_residues"] for part in totals], [part["record_count"] for part in totals],
                        residues, rule)


def _replay_ledger(prepared_fasta: str | Path, part_ids: list[str], stop: int, ledger,
                   rule: str = PARTITION_V1) -> None:
    """Ledger rows of records 1..stop, assigned again by the same rule: needed when
    the packed proteins are abandoned after the split started without a ledger."""
    totals = [{"protein_residues": 0, "record_count": 0} for _ in part_ids]
    for ordinal, (raw, header, taxid, residues) in enumerate(prepared_records(prepared_fasta), 1):
        if ordinal > stop:
            break
        part = _smallest_part(totals, residues, rule)
        totals[part]["protein_residues"] += residues
        totals[part]["record_count"] += 1
        ledger.write(_ledger_row(ordinal, part_ids[part], header, taxid, residues, raw))


class PreparedFormatError(ValueError):
    """The protein FASTA is not in Kaiju's prepared form (the one database build
    needs it; kaiju-convertNR and kaiju-makedb write it)."""


def canonical_record(raw: bytes, header: str) -> bool:
    """'>accession_taxid\\nSEQUENCE\\n' with one upper-case sequence line: the
    record the packed proteins give back byte for byte (packed_reference.write_part_fasta)."""
    end = raw.find(b"\n")
    return (raw[1:end] == header.encode("ascii") and raw.count(b"\n") == 2
            and raw[end + 1:-1].isupper() and raw[end + 1:-1].isalpha())


_CANONICAL_HEADER = re.compile(rb">[!-~]+_([0-9]+)\n")  # '>accession_taxid', nothing after it
_AMINO_LINE = b"ACDEFGHIKLMNPQRSTVWY\n"
_BLOCK_BYTES = 16 << 20
# the raw records _split_canonical holds for all parts together, as PackWriter bounds its
# own (FLUSH_BYTES); each part holds about as much again in its sequence buffer. 16 MiB of raw records a part would
# be ~8 GiB with those at 256 parts, more than the Linux side of a laptop has, and the second split (partition rule
# v2) runs here even when mppack is installed. How the records are cut into writes changes no byte of the pack.
_SPLIT_BUFFER_BYTES = 64 << 20


def _split_canonical(prepared_fasta: Path, taxonomy: Taxonomy, writer, part_ids: list[str],
                     check_cancelled: Callable[[], None] | None,
                     rule: str = PARTITION_V1) -> tuple[int, list[dict]]:
    """split_prepared's rule for a FASTA of canonical records, written to the pack only.

    The same parts, the same pack files and the same prepared_sha256 as the
    record-by-record pass (prepared_records, canonical_record, PackWriter.add),
    at a fraction of its time per protein: nr_euk has ~7 * 10^8 proteins. A
    record that pass would refuse here is refused here too: two lines,
    '>accession_taxid' (printable ASCII, at most 255 bytes, a positive taxon of
    the taxonomy) and one line of the 20 amino acids in upper case.
    """
    count = len(part_ids)
    block = min(_BLOCK_BYTES, _SPLIT_BUFFER_BYTES // count)  # a part's raw records before they are written
    loads, name_loads, records = [0] * count, [0] * count, [0] * count
    seqs, names, raws = ([bytearray() for _ in part_ids] for _ in range(3))
    offs, noffs, ords, taxes = ([array("Q") for _ in part_ids] for _ in range(4))
    digests = [hashlib.sha256() for _ in part_ids]
    known: dict[bytes, int] = {}  # taxon digits -> a taxon of the taxonomy
    match, number, longest, largest = _CANONICAL_HEADER.fullmatch, 0, 0, 0

    def packed(values: array) -> bytes:
        if sys.byteorder != "little":
            values = array("Q", values)
            values.byteswap()
        return values.tobytes()

    def flush(part: int) -> None:
        digests[part].update(raws[part])
        writer.extend(part_ids[part], len(ords[part]), 0, 0, seq=seqs[part].translate(None, b"\n"), names=bytes(names[part]),
                      off=packed(offs[part]), noff=packed(noffs[part]), ord=packed(ords[part]), tax=packed(taxes[part]))
        for buffer in (seqs[part], names[part], raws[part]):
            buffer.clear()
        for values in (offs[part], noffs[part], ords[part], taxes[part]):
            del values[:]

    with prepared_fasta.open("rb", buffering=8 << 20) as stream:
        lines = iter(stream)
        for header in lines:
            sequence = next(lines, b"")
            found = match(header)
            length = len(sequence) - 1
            if (found is None or len(header) > 257 or length < 1 or sequence[-1] != 10
                    or sequence.translate(None, _AMINO_LINE)):
                shown = header[:80].rstrip(b"\r\n").decode("ascii", "replace")
                raise PreparedFormatError(
                    f"Protein record {number + 1} ({shown}) is not in Kaiju's prepared form: one line "
                    f"'>accession_taxid' without a description and one line of the 20 amino acids in upper "
                    f"case. Prepare the FASTA with kaiju-convertNR or kaiju-makedb")
            digits = found[1]
            taxid = known.get(digits)
            if taxid is None:
                taxid = int(digits)
                if taxid < 1:
                    raise ValueError(f"Invalid taxid in prepared protein {header[1:-1].decode('ascii')}")
                taxonomy.lineage(taxid)
                known[digits] = taxid
            part = loads.index(min(loads))  # the smallest residue total, the lowest number on a tie
            if rule != PARTITION_V1 and kaiju_end_of_bwt_error(loads[part] + records[part] + length + 1):
                part = _choose_part(loads, records, length, rule)
            number += 1
            loads[part] = total = loads[part] + length
            name_loads[part] = name_total = name_loads[part] + len(header) - 1
            seqs[part] += sequence
            names[part] += header[1:]
            raw = raws[part]
            raw += header
            raw += sequence
            offs[part].append(total)
            noffs[part].append(name_total)
            ords[part].append(number)
            taxes[part].append(taxid)
            if length > longest:
                longest = length
            if len(header) + length + 1 > largest:
                largest = len(header) + length + 1
            if len(raw) >= block:
                flush(part)
                if check_cancelled is not None:
                    check_cancelled()
            records[part] += 1
    for part in range(count):
        flush(part)
    if writer.supported:
        writer.taxa = set(known.values())
        writer.max_residues, writer.max_record_bytes = longest, largest
        for part, part_id in enumerate(part_ids):
            writer.counts[part_id].update(residues=loads[part], names=name_loads[part])
    return number, [{"record_count": records[part], "protein_residues": loads[part],
                     "prepared_sha256": digests[part].hexdigest()} for part in range(count)]


def _split_native(prepared_fasta: Path, taxonomy: Taxonomy, writer, part_ids: list[str], tool: Path,
                  check_cancelled: Callable[[], None] | None, source_hash: str) -> tuple[int, list[dict]]:
    """_split_canonical in native code (database/native_pack.py): the same parts, pack files and digests.

    mppack checks the form of every record and that its taxon is in the taxonomy (the taxids this module read from
    nodes.dmp, given to it since mppack v2); the lineage of every taxon met is
    read here, as the Python split reads it. mppack's SHA-256 of what it read must be the one taken before."""
    from . import native_pack
    try:
        facts, taxa = native_pack.split(tool, prepared_fasta, taxonomy.parents, part_ids, writer.folder, check_cancelled)
    except native_pack.Refusal as refusal:
        if refusal.kind == "PreparedFormatError":
            raise PreparedFormatError(refusal.message) from None
        raise ValueError(refusal.message) from None
    if facts["source_sha256"] != source_hash:
        raise ValueError("Prepared protein input changed during splitting")
    for number, (taxid, _, _) in enumerate(taxa):
        if check_cancelled is not None and number % 4096 == 0:
            check_cancelled()
        taxonomy.lineage(taxid)
    writer.adopt_native(facts, [taxid for taxid, _, _ in taxa])
    return facts["records"], [{"record_count": part["record_count"], "protein_residues": part["protein_residues"],
                               "prepared_sha256": part["prepared_sha256"]} for part in facts["parts"]]


def split_prepared(prepared_fasta: str | Path, nodes: str | Path,
                   destination: str | Path, part_count: int,
                   check_cancelled: Callable[[], None] | None = None,
                   pack: str | Path | None = None, part_files: bool = True,
                   residue_encoding: str | None = None, pack_tool: str | Path | None = None,
                   on_progress: Callable[[str], None] | None = None) -> dict:
    """Assign each record once to the least-loaded part, retaining its raw bytes.

    With pack, the same pass also writes the packed proteins of every part
    (results/packed_reference.PackWriter) and no ledger: "pack" in the result is
    the pack manifest. When a record is outside the 20 canonical amino acids (or
    the taxonomy cannot be read for the pack), the pack is abandoned, "pack" is
    None and the ledger is written as without pack (records read again).

    part_files=False (the disk-saving build, database/lean_build.py) writes the
    pack only: each part's prepared_sha256 is the digest of the bytes its part
    file would hold, and every record must be canonical (canonical_record), so
    the part file can be written again from the pack and checked by that digest.
    Without a pack there is nothing to fall back to: the split fails.
    residue_encoding is the pack's (PackWriter): 13-bit residues (the only format of
    new databases). A record outside the 20 amino acids abandons the
    pack in either format, so the part files and the ledger are kept as before.
    pack_tool: the mppack binary (database/native_pack.py) does the split without part files of a
    13-bit pack, with the same result; "split_tool" in the result names it.

    No part may end with a Kaiju BWT length in the window of format.kaiju_end_of_bwt_error,
    where Kaiju 1.10.3 counts the last letter wrongly. The split runs by the v1 rule (in native code
    when pack_tool is given); only when that leaves a part in the window, its outputs are removed and
    the proteins are split again in Python by PARTITION_V2 ("partition_rule" says which). A part still
    in the window (one part only, or v2's fallback at a part's last record) refuses the split.
    on_progress gets one line when the split starts again.
    """
    if isinstance(part_count, bool) or not isinstance(part_count, int) or not 1 <= part_count <= 256:
        raise ValueError("Part count must be an integer from 1 to 256")
    destination = Path(destination)

    def remove_outputs() -> None:
        shutil.rmtree(destination, ignore_errors=True)
        if pack is not None:
            shutil.rmtree(pack, ignore_errors=True)
    result = _split_pass(prepared_fasta, nodes, destination, part_count, check_cancelled, pack, part_files,
                         residue_encoding, pack_tool, PARTITION_V1)
    if part_count > 1 and end_of_bwt_report(result["parts"])["parts_in_window"]:
        remove_outputs()
        if on_progress is not None:
            on_progress(f"A part would have a Kaiju BWT length where Kaiju {KAIJU_VERSION} counts wrongly: "
                        "splitting the proteins again (rule v2, in Python)")
        try:
            result = _split_pass(prepared_fasta, nodes, destination, part_count, check_cancelled, pack, part_files,
                                 residue_encoding, None, PARTITION_V2)
        except BaseException:
            remove_outputs()
            raise
    report = end_of_bwt_report(result["parts"])
    if report["parts_in_window"]:
        remove_outputs()
        part = report["parts_in_window"][0]
        length = report["part_bwt_lengths"][part]
        if part_count == 1:
            raise ValueError(f"All these proteins in one Kaiju index have BWT length {length:,} "
                             f"(L mod 65536 = {length % 65536:,}), where Kaiju {KAIJU_VERSION} counts the last letter "
                             "wrongly (docs/kaiju_last_letter_bug.md); plain Kaiju on that whole index is wrong too. "
                             "Build the database in 2 or more parts")
        raise ValueError(f"Part {part} would have a Kaiju BWT length of {length:,} (L mod 65536 = {length % 65536:,}), "
                         f"where Kaiju {KAIJU_VERSION} counts the last letter wrongly (docs/kaiju_last_letter_bug.md), "
                         f"under either partition rule. Build the database with another part count")
    return result


def _require_every_part(count: int, part_count: int, records: list, part_ids: list) -> None:
    if count < part_count:
        raise ValueError("There must be at least one protein per part")
    if 0 in records:  # v2 may pass a part by when a record would land it in the window
        raise ValueError(f"Part {part_ids[records.index(0)]} would hold no protein when no part may have a Kaiju BWT "
                         f"length where Kaiju {KAIJU_VERSION} counts wrongly (docs/kaiju_last_letter_bug.md). "
                         "Build the database with another part count")


def _split_pass(prepared_fasta, nodes, destination: Path, part_count: int, check_cancelled, pack, part_files: bool,
                residue_encoding, pack_tool, rule: str) -> dict:
    """One split by rule (split_prepared)."""
    if not part_files and pack is None:
        raise ValueError("A split without part files needs the packed proteins")
    if residue_encoding is None:
        from metapool.results.packed_reference import PACKED
        residue_encoding = PACKED
    destination.mkdir(parents=True, exist_ok=False)
    taxonomy = Taxonomy.from_nodes(nodes)
    paths = [destination / f"part{part + 1:04d}.faa" for part in range(part_count)]
    totals = [{"id": path.stem, "prepared": path.name, "record_count": 0,
               "protein_residues": 0} for path in paths]
    part_ids = [part["id"] for part in totals]
    ledger_path = destination / "records.jsonl"
    streams, writer, ledger, manifest = [], None, None, None
    count, residues_total = 0, 0
    source_hash = sha256_file(prepared_fasta)

    def open_ledger(replayed: int):
        stream = ledger_path.open("w", encoding="utf-8", newline="\n")
        _replay_ledger(prepared_fasta, part_ids, replayed, stream, rule)
        return stream

    if not part_files:
        from metapool.results.packed_reference import PackWriter
        writer = PackWriter(pack, part_ids, encoding=residue_encoding)
        from metapool.results.packed_reference import PACKED
        native = pack_tool is not None and residue_encoding == PACKED and rule == PARTITION_V1
        try:
            if native:
                count, facts = _split_native(Path(prepared_fasta), taxonomy, writer, part_ids,
                                             Path(pack_tool), check_cancelled, source_hash)
            else:
                count, facts = _split_canonical(Path(prepared_fasta), taxonomy, writer, part_ids, check_cancelled,
                                                rule)
            _require_every_part(count, part_count, [fact["record_count"] for fact in facts], part_ids)
            manifest = writer.finish(nodes, check_cancelled)
            if manifest is None:
                raise ValueError("The taxonomy cannot be read for the packed proteins: "
                                 "a split without part files needs them")
            if sha256_file(prepared_fasta) != source_hash:
                raise ValueError("Prepared protein input changed during splitting")
        finally:
            if writer.supported:
                writer._close()
        for part, fact in zip(totals, facts):
            part.update(fact)
        from .native_pack import BUILD_ID as PACK_TOOL
        return {"record_count": count, "protein_residues": sum(fact["protein_residues"] for fact in facts),
                "parts": totals, "source_sha256": source_hash, "ledger_sha256": None,
                "partition_rule": rule, "pack": manifest,
                "split_tool": PACK_TOOL if native else None}
    try:
        if pack is not None:
            from metapool.results.packed_reference import PackWriter
            writer = PackWriter(pack, part_ids, encoding=residue_encoding)
        else:
            ledger = open_ledger(0)
        streams = [path.open("wb") for path in paths]
        for count, (raw, header, taxid, residues) in enumerate(prepared_records(prepared_fasta), 1):
            if check_cancelled is not None:
                check_cancelled()
            taxonomy.lineage(taxid)
            part = _smallest_part(totals, residues, rule)
            streams[part].write(raw)
            if writer is not None and writer.supported:
                writer.add(part_ids[part], count, header, taxid, raw, residues)
                if not writer.supported:  # abandoned at this record
                    ledger = open_ledger(count - 1)
            if ledger is not None:
                ledger.write(_ledger_row(count, part_ids[part], header, taxid, residues, raw))
            totals[part]["record_count"] += 1
            totals[part]["protein_residues"] += residues
            residues_total += residues
        _require_every_part(count, part_count, [part["record_count"] for part in totals], part_ids)
        if writer is not None and writer.supported:
            manifest = writer.finish(nodes, check_cancelled)
            if manifest is None:  # abandoned at the end (taxonomy)
                ledger = open_ledger(count)
        if sha256_file(prepared_fasta) != source_hash:
            raise ValueError("Prepared protein input changed during splitting")
    finally:
        for stream in streams:
            stream.close()
        if ledger is not None:
            ledger.close()
        if writer is not None and writer.supported:
            writer._close()
    for part, path in zip(totals, paths):
        part["prepared_sha256"] = sha256_file(path)
    return {"record_count": count, "protein_residues": residues_total, "parts": totals,
            "source_sha256": source_hash,
            "ledger_sha256": sha256_file(ledger_path) if manifest is None else None,
            "partition_rule": rule, "pack": manifest}


class _BuildRunner(ProcessRunner):
    def __init__(self, command_log: Path, **kwargs):
        super().__init__(**kwargs)
        self.command_log = command_log

    def run(self, argv, **kwargs):
        start, error = time.monotonic(), None
        try:
            return super().run(argv, **kwargs)
        except Exception as caught:
            error = f"{type(caught).__name__}: {caught}"
            raise
        finally:
            with self.command_log.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(json.dumps({"argv": argv, "cwd": str(kwargs["cwd"]),
                                         "stdout": str(kwargs["stdout"]), "stderr": str(kwargs["stderr"]),
                                         "elapsed_seconds": time.monotonic() - start,
                                         "sampled_engine_peak_rss_mb": self.last_peak_rss_mb,
                                         "termination": self.last_termination,
                                         "error": error}, ensure_ascii=False) + "\n")


def _manifest(root: Path, db_id: str, engine: EnginePin, parts: list[dict], *,
              record_count: int, protein_residues: int, provenance: dict,
              names: bool, record_ledger: dict | None = None,
              execution_context: dict | None = None, protein_pack: dict | None = None) -> dict:
    data = {"schema_version": 1, "db_id": _identifier(db_id), "ready": True,
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "index_format": engine.index_format, "required_patchset": None,
            "taxonomy": {"path": "nodes.dmp", "sha256": sha256_file(root / "nodes.dmp")},
            "record_count": record_count, "protein_residues": protein_residues,
            "parts": parts, "provenance": provenance,
            "builder": {"build_id": engine.build_id, "upstream_commit": engine.upstream_commit,
                        "manifest_sha256": engine.manifest_hash},
            "equivalence": {"partitioned_certified": False,
                            "report": "docs/equivalence_report.md",
                            "known_limitations": [f"Kaiju {KAIJU_VERSION} MEM tie/endpoint semantics",
                                                  f"Kaiju {KAIJU_VERSION} Greedy global search frontier"]}}
    # each part's Kaiju BWT length, and whether one whole index of these proteins would be in the window
    # where Kaiju 1.10.3 counts wrongly (then plain Kaiju on that whole index is not a correct reference)
    data["kaiju_end_of_bwt"] = report = end_of_bwt_report(parts)
    if report["whole_index_in_window"]:
        data["equivalence"]["known_limitations"].append(
            f"Kaiju {KAIJU_VERSION} end-of-BWT error: one whole index of these proteins (BWT length "
            f"{report['whole_index_bwt_length']}) is in the window where Kaiju counts the last letter wrongly, "
            "so plain Kaiju on it is not a correct reference; the parts are outside it")
    if names:
        data["names"] = {"path": "names.dmp", "sha256": sha256_file(root / "names.dmp")}
    if record_ledger:
        data["record_ledger"] = record_ledger
    if protein_pack:
        data["protein_pack"] = protein_pack
    if execution_context is not None:
        data["execution_context"] = execution_context
    return data


def _json_snapshot(value: dict | None, label: str) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise TypeError(f"{label} must be a JSON object")
    return json.loads(json.dumps(value, allow_nan=False))


def _source_pin(path: str | Path, check_cancelled: Callable[[], None]) -> dict:
    """Hash an input with bounded memory and cancellation between chunks."""
    path = Path(path).resolve(strict=True)
    digest, size = hashlib.sha256(), 0
    with path.open("rb") as stream:
        while True:
            check_cancelled()
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return {"path": str(path), "sha256": digest.hexdigest(), "size_bytes": size}


def _verify_receipts(receipts: dict, sources: dict) -> None:
    if set(receipts) != set(sources):
        raise EngineError("Input receipts must identify prepared_fasta, nodes and names")
    for role, pin in sources.items():
        receipt = receipts[role]
        if pin is None:
            if receipt is not None:
                raise EngineError(f"Unexpected input receipt: {role}")
            continue
        if (not isinstance(receipt, dict) or isinstance(receipt.get("schema_version"), bool)
                or receipt.get("schema_version") != 1):
            raise EngineError(f"Invalid input receipt: {role}")
        if (receipt.get("sha256") != pin["sha256"]
                or isinstance(receipt.get("size_bytes"), bool)
                or not isinstance(receipt.get("size_bytes"), int)
                or receipt.get("size_bytes") != pin["size_bytes"]):
            raise EngineError(f"Input receipt hash/size differs: {role}")
        for field in ("path", "native_path"):
            value = receipt.get(field)
            if not isinstance(value, str) or Path(value).resolve(strict=True) != Path(pin["path"]):
                raise EngineError(f"Input receipt native path differs: {role}")


@contextmanager
def _one_builder(destination: Path):
    """One builder per database, whatever window or command began it: a second one would take the first's staging for an
    interrupted build of its own and stop its programs. The scripts' builders hold the same file. It stays."""
    from metapool.runtime.store import JobError, exclusive_file     # the store knows nothing of databases
    lock = exclusive_file(destination.with_name(f".{destination.name}.building.lock"))
    try:
        lock.__enter__()
    except JobError as error:
        raise EngineError(f"The database {destination.name} is being built already. Nothing was started") from error
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


def build_database(engine: EnginePin, prepared_fasta: str | Path, nodes: str | Path,
                   destination: str | Path, db_id: str, part_count: int, threads: int = 1,
                   names: str | Path | None = None,
                   on_progress: Callable[[str], None] | None = None,
                   cancel_event: threading.Event | None = None,
                   memory_budget_mb: int | None = None,
                   source_provenance: dict | None = None,
                   execution_context: dict | None = None,
                   protein_pack: bool = True,
                   before_publication: Callable[[Path, dict], None] | None = None) -> Path:
    """Build offline indexes; publish database.json only after all parts validate.

    This is the one database build: the disk-saving build of
    database/lean_build.py (packed proteins in 13 bits, one part FASTA at a
    time). source_provenance holds the receipts of the
    imported inputs (prepared_fasta, nodes, names): each is checked against its
    input here and kept as provenance["input_receipts"]. A failed or cancelled
    build keeps its staging (.<db-id>.lean-building beside the destination):
    the same call continues it. before_publication(staging, manifest) is the
    caller's own acceptance check of the complete, pinned staged package; if it
    raises, nothing is published.
    """
    if protein_pack is not True:
        raise ValueError("Every database keeps its packed proteins (part FASTA files and a ledger "
                         "are not written)")
    _identifier(db_id)
    destination = Path(destination).absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Database package already exists; choose a new version ID")
    cancelled = cancel_event if cancel_event is not None else threading.Event()

    def check_cancelled():
        if cancelled.is_set():
            raise ProcessCancelled("Database building was cancelled")
    receipts = _json_snapshot(source_provenance, "Source provenance")
    if receipts is not None:
        sources = {"prepared_fasta": _source_pin(prepared_fasta, check_cancelled),
                   "nodes": _source_pin(nodes, check_cancelled),
                   "names": _source_pin(names, check_cancelled) if names is not None else None}
        _verify_receipts(receipts, sources)
    destination.parent.mkdir(parents=True, exist_ok=True)
    from .lean_build import build_database_lean  # lean_build imports this module
    with _one_builder(destination):
        return build_database_lean(engine, prepared_fasta, nodes, destination, db_id, part_count, threads=threads,
                                   names=names, on_progress=on_progress, memory_budget_mb=memory_budget_mb,
                                   execution_context=execution_context, input_receipts=receipts,
                                   before_publication=before_publication, cancel_event=cancelled)


def import_database(source: str | Path, catalog_root: str | Path, engine: EnginePin) -> Path:
    """Install a portable package, copying only declared, hash-verified artifacts."""
    source = Path(source).resolve()
    pin = DatabaseCatalog.pin(source, engine)
    manifest = json.loads(pin.manifest.read_text(encoding="utf-8"))
    db_id = _identifier(pin.db_id)
    catalog_root = Path(catalog_root).resolve()
    catalog_root.mkdir(parents=True, exist_ok=True)
    destination = catalog_root / db_id
    if source == destination:
        return destination
    if destination.exists():
        raise FileExistsError("This database version is already installed")
    artifacts = {manifest["taxonomy"]["path"]: manifest["taxonomy"]["sha256"]}
    for field in ("names", "record_ledger"):
        if field in manifest:
            artifacts[manifest[field]["path"]] = manifest[field]["sha256"]
    for part in manifest["parts"]:
        artifacts[part["index"]] = part["sha256"]
        if "prepared" in part:
            artifacts[part["prepared"]] = part["prepared_sha256"]
    if "protein_pack" in manifest:
        relative = manifest["protein_pack"]["path"]
        pack_manifest = contained_path(source, relative)
        if sha256_file(pack_manifest) != manifest["protein_pack"]["sha256"]:
            raise EngineError("Declared database artifact changed: " + relative)
        artifacts[relative] = manifest["protein_pack"]["sha256"]
        folder = relative.rsplit("/", 1)[0] if "/" in relative else ""
        for item in json.loads(pack_manifest.read_text(encoding="utf-8"))["files"]:
            if Path(item["path"]).name != item["path"]:
                raise EngineError("Packed protein file outside its folder")
            artifacts[f"{folder}/{item['path']}" if folder else item["path"]] = item["sha256"]
    staging = staging_directory(catalog_root, f".{db_id}.installing-")
    try:
        for relative, expected in artifacts.items():
            original = contained_path(source, relative)
            if sha256_file(original) != expected:
                raise EngineError(f"Declared database artifact changed: {relative}")
            target = contained_path(staging, relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original, target)
            if sha256_file(target) != expected:
                raise EngineError(f"Copied database artifact differs: {relative}")
        pin.verify(engine)
        shutil.copyfile(pin.manifest, staging / "database.json")
        if sha256_file(staging / "database.json") != pin.manifest_sha256:
            raise EngineError("Database manifest changed while copying")
        DatabaseCatalog.pin(staging, engine)
        write_methods(staging)  # which methods the database is for
        publish_directory(staging, destination)
    except BaseException:
        # a failed or stopped import leaves no copy behind (it can be hundreds of
        # GB); the source package is untouched and the import can simply be started again.
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        raise
    return destination

