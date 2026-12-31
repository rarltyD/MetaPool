"""Reference packages: a database of the 16S or 18S gene or of the ITS that the user downloaded, as VSEARCH's SINTAX reads it.

    <references>/<id>/reference.json   what it is, where it came from, how it was read, the SHA-256 of every file
                      whole.fa.gz      every sequence: >accession;tax=d:Bacteria,p:Bacillota,…;
                      V3-V4.fa.gz      only the letters between the primers of a pair, one file per region; not for the ITS, whose
                                       sequences are compared whole: most of them have no part of the genes where the primers stand

Databases write the place of a sequence in their own ways and change them from one release to the next. A guess gives
names that look right and are wrong, so nothing is guessed: a known form is recognised by its headers and every header
of the file must keep to it; for any other the user says what the fields are. MetaGenus downloads nothing.

SINTAX knows a rank by one letter, and VSEARCH takes nine letters in one order, whatever they are called: reference.json says
which rank each of them is here. The nine ranks of PR2 are not those of the bacteria.
"""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import gzip
import json
import os
from pathlib import Path
import re
import shutil
import uuid
import zlib

from metapool import display_version
from metapool.engines.kaiju.registry import sha256_file
from metapool.genus import NAME
from metapool.genus.genes import GENES
from metapool.genus.primers import CUSTOM, IUPAC, Pair, reverse_complement
from metapool.genus.tools import Programs
from metapool.genus.words import GenusError, Text

SCHEMA = 2   # 1: of the 16S alone, with the usual ranks, and it says neither
KIND = "metagenus-reference"
WHOLE = "whole"
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
RANKS = {"d": "domain", "k": "kingdom", "p": "phylum", "c": "class", "o": "order", "f": "family", "g": "genus",
         "s": "species"}
# As PR2 calls its ranks, under VSEARCH's nine letters in VSEARCH's order.
PR2_RANKS = dict(zip("dkpcofgst", ("domain", "supergroup", "division", "subdivision", "class", "order", "family", "genus", "species")))
NOT_READ = "-"  # a field of a path that is no rank
# What databases write where there is no name; SINTAX would take it for one. SILVA 144 has three spellings of the first.
FILLER = re.compile(r"incertae[ _-]sedis\??|uncultured([ _-]\w+)?|unidentified([ _-]\w+)?|unclassified([ _-].*)?|unknown([ _-]\w+)?|"
                    r"metagenome|ambiguous[ _]taxa|unassigned", re.IGNORECASE)
# PR2 repeats the last name with _X, _XX… at every rank without a name of its own, and writes _sp. for a species without one. What it
# took from elsewhere has Unclassified-Harrimaniidae and Rhizobiales_Incertae_Sedis. The mark of an organelle stands behind any of them.
PR2_FILLER = re.compile(rf"({FILLER.pattern}|.+(?-i:_X+)(_sp\.?)?|.+_sp\.?|.+incertae[ _-]?sedis)(:\w+)?", re.IGNORECASE)
# UNITE: Ascomycota_cls_Incertae_sedis, and Alternaria_sp for a species that has no name yet, in some releases with a code behind it.
# Fusarium_oxysporum_f._sp._cubense has a name: a special form of that species.
UNITE_FILLER = re.compile(FILLER.pattern + r"|.+_incertae_sedis|.+(?<!_f)(?<!_f\.)_sp\.?(_.*)?", re.IGNORECASE)
# How many errors a primer may have in a sequence of the database, as a share of its letters. Each is a search of its own and the
# best of what they find is taken: cutadapt takes the first place that fits, not the best one, and looked for with 0.2 alone the
# primers of V3-V4 were found too early in 32,000 sequences of SILVA 144 that have them letter for letter; 70 genera were lost.
ERRORS = ("0", "0.1", "0.2")
CUT = ("-O", "15", "--discard-untrimmed")
KEPT_OF_THE_TAIL = 12   # first letters of Pair.tail that a sequence must have to its end, one of them may be another
TRIED = 200  # sequences of a cut that are named with the cut itself, to see that the names come through
LISTED = 12  # fillers of a database that reference.json names one by one
BLOCK = 1 << 24
_LETTERS = "".join(IUPAC).encode()
_TO_DNA = bytes.maketrans(b"Uu" + _LETTERS.lower(), b"TT" + _LETTERS)


def memory_mb(letters: int) -> int:
    """What SINTAX needs for a reference of so many letters, a little more than was measured on SILVA 144: 690 MB for 159
    million letters, 1,020 for 260, 3,220 for 955, 4,770 for 1,372."""
    return round(160 + 3.4 * letters / 1e6)


# --- the forms of headers ------------------------------------------------------------------------------------------

class Unfit(ValueError):
    """A header that is not written as its form says."""


class Form:
    """How a database writes where a sequence belongs, and which gene it is of. `read` gives (accession, SINTAX's list of ranks) of
    a header."""

    def __init__(self, name: Text, fields: str, notes: list[str], split: Callable[[str], tuple[str, list[tuple[str, str]]]], gene: str = "16S",
                 ranks: dict[str, str] = RANKS):
        self.name, self.fields, self.notes, self.gene, self.ranks = name, fields, notes, gene, ranks
        self._split, self._known, self._order = split, {}, "".join(ranks)
        self._filler = {"18S": PR2_FILLER, "ITS": UNITE_FILLER}.get(gene, FILLER)
        self.fillers, self.renamed = Counter(), {}

    def read(self, header: str) -> tuple[str, str]:
        try:
            accession, places = self._split(header)
            if not accession or ";tax=" in accession or not places:
                raise Unfit
            key = tuple(places)
            if key not in self._known:
                self._known[key] = self._ranks(places)
        except Unfit:
            raise GenusError("A header of the database is not written as «{form}» says: {header}. Take the file as the database "
                             "gives it out, or name its fields", form=self.name, header=header[:200]) from None
        return accession, self._known[key]

    def _ranks(self, places: list[tuple[str, str]]) -> str:
        found, last = [], -1
        for letter, name in places:
            order = self._order.find(letter)
            if order <= last:
                raise Unfit
            last, name = order, name.strip()
            # UNITE has sequences of no known kingdom. Their first name stays as it is: `nameless` knows them by it.
            if self._filler.fullmatch(name) and (found or self.gene != "ITS"):
                self.fillers[name] += 1
            elif name:
                clean = re.sub("[,;]", " ", name)  # the two characters SINTAX cannot have in a name
                if self.renamed.setdefault(letter + clean, name) != name:
                    raise RuntimeError(f"Two names of the database would become one: {name}, {self.renamed[letter + clean]}")
                found.append(f"{letter}:{clean}")
        if not found or self.ranks[found[0][0]] not in ("domain", GENES[self.gene].first):
            raise Unfit
        return ",".join(found)


def _silva(fields: str):
    """SILVA's own FASTA: `accession.start.stop Bacteria;…;genus;name of the organism`."""
    def split(header: str):
        accession, _, path = header.partition(" ")
        names = path.split(";")
        if names[0] == "Eukaryota":  # 2 to 20 fields, of no use here: a 16S analysis asks only whether it is one
            return accession, [("d", names[0])]
        if names[0] not in ("Bacteria", "Archaea") or len(names) > len(fields) or (len(names) < len(fields) and "k" in fields):
            raise Unfit
        return accession, list(zip(fields, names[:-1]))
    return split


def _pr2(header: str):
    """PR2's FASTA with long headers: `accession|gene|organelle|what it is|domain|supergroup|…|species`."""
    fields = header.split("|")
    names = fields[-len(PR2_RANKS):]
    if len(fields) <= len(PR2_RANKS) or names[0].partition(":")[0] not in DOMAINS:
        raise Unfit
    return fields[0].strip(), list(zip(PR2_RANKS, names))


def nameless(tax: str) -> bool:
    """Whether a sequence of the ITS is called a fungus and nothing more, or not even that. UNITE has 17,000 of them, and many are as near to
    a well known fungus as its own are. SINTAX gives them their part of the votes: Alternaria, Naganishia and Rhizoctonia of a mixture of
    known fungi came out as «Fungi» (docs/amplicon_design.md, 3.4). What is called an animal or a plant and nothing more is no such
    sequence: by it others of its kind are known for no fungi."""
    letter, _, name = tax.partition(":")
    return "," not in tax and (letter == "d" or name == "Fungi" or bool(UNITE_FILLER.fullmatch(name)))


DOMAINS = ("Bacteria", "Archaea", "Eukaryota", "Eukarya")


def _first(places: list[tuple[str, str]], gene: str) -> list[tuple[str, str]]:
    """The highest rank under its own letter: older releases of some databases call the domain a kingdom, and of UNITE the kingdom a
    domain. Where both are there, both are right."""
    if places and places[0][0] in ("d", "k") and not (len(places) > 1 and places[1][0] in ("d", "k")):
        letter, name = places[0]
        places[0] = "d" if gene == "16S" or name.strip() in DOMAINS else "k" if gene == "ITS" else letter, name
    return places


def _row(table: dict[str, str], accession: str) -> str:
    if accession not in table:
        raise GenusError("The table of names has no line for the sequence {accession}", accession=accession)
    return table[accession]


def _prefixed(table: dict[str, str] | None, gene: str):
    """`d__Bacteria;p__Bacillota;…`, in the header (GTDB, UNITE) or in a table beside the sequences (Greengenes2, QIIME)."""
    def split(header: str):
        accession, _, path = header.partition(" ")
        if table is not None:
            path = _row(table, accession)
        elif found := re.match(r"(\S+?)[ |](?=[dk]__)", header):
            accession, path = found[1], header[found.end():]
        path = re.sub(r"\s+\[\w+=.*$|;sh__SH[^;]*$", "", path)  # GTDB: [locus_tag=…] [location=…]; UNITE: the code of the species
        places = [re.fullmatch(r"([dkpcofgs])__(.*)", field.strip()) for field in path.strip().rstrip(";").split(";")]
        if not all(places):
            raise Unfit
        return accession, _first([(place[1], place[2]) for place in places], gene)
    return split


def _sintax(gene: str):
    def split(header: str):
        accession, _, path = header.partition(";tax=")
        places = [re.fullmatch(r"\s*([a-z]):(.*)", field) for field in path.split(";")[0].split(",") if field.strip()]
        if not accession.split() or not all(places) or ";tax=" in path:
            raise Unfit
        return accession.split()[0], _first([(place[1], place[2]) for place in places], gene)
    return split


def _named_fields(fields: str, table: dict[str, str] | None):
    """What the user says: a letter for every field between the semicolons, - for one that is not to be read."""
    def split(header: str):
        accession, _, path = header.partition(" ")
        path = path if table is None else _row(table, accession)
        names = path.strip().rstrip(";").split(";")
        if len(names) != len(fields):
            raise Unfit
        return accession, [(letter, name) for letter, name in zip(fields, names) if letter != NOT_READ]
    return split


def _gene(first: list[str], said: str) -> str:
    """Which gene a database is of: what the user says, or by the highest names of its first sequences."""
    names = {name.strip() for name in first}
    found = said or next((gene for gene in ("16S", "ITS", "18S") if names & GENES[gene].own), "")
    if not found:
        raise GenusError("MetaGenus cannot tell which gene this database is of. Say it: {genes}", genes=list(GENES))
    # What is said may be meant for another file, or be left from the last one. A database of fungi may begin with plants, and one of
    # the 18S may have bacteria beside its eukaryotes.
    if names & GENES["16S"].own if found == "ITS" else not names & GENES[found].own:
        raise GenusError("This is no database of the {gene}: its sequences belong to {names}", gene=found, names=sorted(names - {""})[:5])
    return found


# {form: whether a header looks like it}, in the order in which they are tried.
FORMS: dict[str, Callable[[str], object]] = {
    "marked": re.compile(r"\S+[ |][dk]__").match,
    "SINTAX": lambda header: ";tax=" in header,
    "PR2": lambda header: len(cut := header.split("|")) > len(PR2_RANKS) and cut[-len(PR2_RANKS)].partition(":")[0] in DOMAINS,
    "SILVA": re.compile(r"\S+\.\d+\.\d+ (Bacteria|Archaea|Eukaryota);.*").fullmatch}


def recognise(headers: list[str], table: dict[str, str] | None = None, fields: str = "", gene: str = "") -> Form:
    """The form of a database by its first headers. Raises with the headers themselves when it is not a known one. `gene`: what the
    user says of it, for a form that does not say it."""
    paths = [header.partition(" ")[2] if table is None else _row(table, header.partition(" ")[0]) for header in headers]
    if fields:
        gene = _gene([path.strip().split(";")[0] for path in paths], gene)
        if not re.fullmatch("[dk][kpcofgs-]*" if gene == "ITS" else "d[kpcofgs-]*", fields) or fields.replace(NOT_READ, "") != "".join(
                letter for letter in RANKS if letter in fields):
            raise GenusError("The fields are named by letters in the order of the ranks: d k p c o f g s, d first (for the ITS it may be k), "
                             "and - for a field that is no rank")
        return Form(Text("fields {fields}", fields=fields), fields, [], _named_fields(fields, table), gene)
    form = "marked" if table is not None else next((name for name, fits in FORMS.items() if headers and fits(headers[0])), "")
    odd = next((header for header in headers if table is None and form and not FORMS[form](header)), "")
    if odd:
        raise GenusError("The headers of this file are not written in one way: {first}, but {other}", first=headers[0][:200], other=odd[:200])
    if form == "marked":
        marked = [re.search(r"(?:^|[ |])[dk]__([^;]*)", text) for text in (headers if table is None else paths)]
        gene = _gene([found[1] for found in marked if found], gene)
        return Form(Text("ranks marked d__, p__, …"), "", [], _prefixed(table, gene), gene)
    if form == "SINTAX":
        if re.search(rf";tax=k:({'|'.join(DOMAINS)})\b[^,]*,d:", headers[0]):
            raise GenusError("This is PR2's file for UTAX, in which two of its ranks are joined into one. Take the file "
                             "pr2_version_…_SSU_taxo_long.fasta.gz of the same release")
        gene = _gene([header.partition(";tax=")[2].rstrip(";").split(",")[0].partition(":")[2] for header in headers], gene)
        return Form(Text("SINTAX"), "", [], _sintax(gene), gene)
    if form == "PR2":
        return Form(Text("PR2, since release 5"), "", [], _pr2, "18S", PR2_RANKS)
    if form == "SILVA":
        counts = Counter(len(path.split(";")) for path in paths if not path.startswith("Eukaryota;"))
        if set(counts) == {8}:
            return Form(Text("SILVA, since release 144"), "dkpcofg" + NOT_READ, [
                "The last field is the name its depositor gave the organism; SILVA does not check it, and it is left out."],
                _silva("dkpcofg" + NOT_READ))
        if counts and max(counts) == 7:
            return Form(Text("SILVA, before release 144"), "dpcofg" + NOT_READ, [
                "The last field is the name its depositor gave the organism; SILVA does not check it, and it is left out."],
                _silva("dpcofg" + NOT_READ))
    raise GenusError("MetaGenus does not know how this database writes where a sequence belongs. It knows SILVA's own FASTA, PR2's file "
                     "taxo_long, ranks marked d__, p__… (GTDB; Greengenes2 with its table of names) and SINTAX (UNITE). For another one "
                     "name the fields. The first header: {header}", header=headers[0][:200] if headers else "")


def read_table(path: Path) -> dict[str, str]:
    """accession -> path of a table of names (tab between them; a line of titles is left out)."""
    found = {}
    stream, raw = _opened(path)
    with _or_damaged(path), _to_the_end(path), raw, stream:
        for number, line in enumerate(stream):
            parts = line.decode("utf-8", "replace").rstrip("\r\n").split("\t")
            if len(parts) < 2:
                raise GenusError("The table of names {file} has no tab in line {number}", file=path.name, number=number + 1)
            if number or "__" in parts[1] or ";" in parts[1]:
                # Two rows of one accession that do not agree: the later one would win without a word, and the
                # lineage of that sequence in the reference would be whichever row the file holds last.
                if found.get(parts[0].strip(), parts[1]) != parts[1]:
                    raise GenusError("The table of names {file} gives {accession} two lineages; line {number} is the second",
                                     file=path.name, accession=parts[0].strip(), number=number + 1)
                found[parts[0].strip()] = parts[1]
    return found


# --- reading and writing -------------------------------------------------------------------------------------------

def _opened(path: Path):
    """(the file unpacked, the file itself: how far it is read)."""
    raw = path.open("rb")
    packed = raw.read(2) == b"\x1f\x8b"
    raw.seek(0)
    return (gzip.GzipFile(fileobj=raw) if packed else raw), raw


@contextmanager
def _to_the_end(path: Path) -> Iterator[None]:
    """A download that broke off leaves an archive without its end: the usual reason why a database cannot be read."""
    try:
        yield
    except (EOFError, zlib.error, gzip.BadGzipFile):
        raise GenusError("{file} is damaged or was not downloaded to the end. Download it again", file=path.name) from None


@contextmanager
def _or_damaged(path: Path, check: Callable[[], None] = lambda: None) -> Iterator[None]:
    """A hole in the middle of an archive comes out as strange letters, and only the archive's end tells that it is damaged.
    So the archive is read to its end before the fault is given to the database."""
    try:
        yield
    except GenusError:
        stream, raw = _opened(path)
        with raw, stream, _to_the_end(path):
            while stream is not raw and stream.read(BLOCK):
                check()
        raise


def records(path: Path, check: Callable[[], None] = lambda: None,
            progress: Callable[[float], None] = lambda share: None) -> Iterator[list[tuple[bytes, bytes]]]:
    """(header, letters with their line ends) of a FASTA, a list of them at a time."""
    size = path.stat().st_size or 1
    stream, raw = _opened(path)
    with raw, stream:
        data, first = b"", True
        while True:
            check()
            with _to_the_end(path):
                block = stream.read(BLOCK)
            data += block
            if first and data[:1] != b">":
                raise GenusError("{file} is not a FASTA file: it does not begin with >", file=path.name)
            first = False
            end = data.rfind(b"\n>") if block else len(data)
            if end > 0:
                yield [record.partition(b"\n")[::2] for record in data[1:end].split(b"\n>")]
                data = data[end + 1:]
            progress(raw.tell() / size)
            if not block:
                return


def first_headers(path: Path, count: int = 3000) -> list[str]:
    found = []
    for block in records(path):
        found += [header.decode("utf-8", "replace").strip() for header, _ in block]
        if len(found) >= count:
            break
    return found[:count]


def packed(blocks: Iterator[bytes], path: Path, threads: int) -> None:
    """Writes gzip in several threads: every block is a member of its own, as in a file joined of several. The same
    blocks give the same bytes."""
    waiting = deque()
    with ThreadPoolExecutor(threads) as pool, path.open("xb") as out:
        for block in blocks:
            waiting.append(pool.submit(gzip.compress, block, 6, mtime=0))
            while len(waiting) > threads:
                out.write(waiting.popleft().result())
        while waiting:
            out.write(waiting.popleft().result())


class Counts:
    """What a file of a package holds."""

    def __init__(self, ranks: dict[str, str] = RANKS):
        self.called = ranks     # {letter: rank}
        self.sequences = self.letters = 0
        self.domains, self.ranks, self.lengths, self.names = Counter(), Counter(), Counter(), {}

    def add(self, tax: str, letters: int) -> None:
        self.sequences += 1
        self.letters += letters
        self.lengths[letters] += 1
        self.ranks[tax] += 1

    def summary(self) -> dict:
        named, names = Counter(), {}
        for tax, count in self.ranks.items():
            end = -1
            for place in tax.split(","):
                end += 1 + len(place)
                named[place[0]] += count
                names.setdefault(place[0], set()).add(tax[:end])     # with all that stands above it
            self.domains[tax.split(",")[0][2:]] += count    # of the ITS the kingdoms
        return {"sequences": self.sequences, "letters": self.letters, "domains": dict(self.domains.most_common()),
                "named": {rank: named[letter] for letter, rank in self.called.items() if named[letter]},
                "different_names": {rank: len(names[letter]) for letter, rank in self.called.items() if letter in names},
                "length": dict(zip(("shortest", "middle", "longest"), self.span((0, 0.5, 1)))), "sintax_mb": memory_mb(self.letters)}

    def span(self, shares) -> list[int]:
        """The lengths below which these shares of the sequences are."""
        found, passed, order = [], 0, sorted(self.lengths)
        for share in shares:
            passed = 0
            for length in order:
                passed += self.lengths[length]
                if passed >= share * self.sequences:
                    break
            found.append(length)
        return found


def convert(source: Path, form: Form, target: Path, threads: int, check: Callable[[], None],
            progress: Callable[[float], None]) -> dict:
    """The whole database as SINTAX reads it; returns what it holds."""
    counts, seen, left_out = Counts(form.ranks), set(), 0

    def blocks():
        nonlocal left_out
        for block in records(source, check, progress):
            out = []
            for header, body in block:
                accession, tax = form.read(header.decode("utf-8", "replace").strip())
                letters = body.translate(_TO_DNA, b"\r\n \t")
                if not letters or letters.translate(None, _LETTERS) or accession in seen:
                    raise GenusError("The sequence {accession} is empty, is there twice, or has other characters than the letters of "
                                     "DNA and RNA. Take the file of the database that is not aligned", accession=accession)
                seen.add(accession)
                if form.gene == "ITS" and nameless(tax):
                    left_out += 1
                    continue
                counts.add(tax, len(letters))
                out.append(b">%s;tax=%s;\n%s\n" % (accession.encode(), tax.encode(), letters))
            yield b"".join(out)
    packed(blocks(), target, threads)
    if not counts.sequences:
        raise GenusError("No sequence of the database is named further than a kingdom: the reads would get no names from it")
    return {**counts.summary(), **({"nameless_left_out": left_out} if form.gene == "ITS" else {})}


def cut(programs: Programs, folder: Path, pair: Pair, name: str, threads: int, check: Callable[[], None], ranks: dict[str, str]) -> dict:
    """<name>.fa.gz: of every sequence of whole.fa.gz the letters between the primers; one without both is left out.
    Returns the entry of reference.json."""
    plain, last = folder / f"{name}.fa", reverse_complement(pair.reverse)
    searches = [part for errors in ERRORS for part in ("-g", f"{pair.forward};e={errors}...{last};e={errors}")]
    record = programs("cut the reference", folder, "cutadapt", *searches, *CUT, "--minimum-length", pair.shortest, "--maximum-length",
                      pair.longest, "-j", threads, "-o", plain.name, f"{WHOLE}.fa.gz")
    ended = _that_end_before(programs, folder, pair, plain, threads, check) if pair.tail else {}
    if not plain.stat().st_size:
        raise GenusError("No sequence of the database has both primers, {forward} and {reverse}: there is nothing to cut out",
                         forward=pair.forward, reverse=pair.reverse)
    counts, some = Counts(ranks), []
    with plain.open("rb") as source:
        every = max(1, sum(block.count(b">") for block in iter(lambda: source.read(BLOCK), b"")) // TRIED)

    def blocks():
        for block in records(plain, check):
            out = []
            for header, letters in block:
                out.append(b">%s\n%s\n" % (header, letters.strip()))
                if counts.sequences % every == 0 and len(some) < TRIED:
                    some.append(out[-1])
                counts.add(header.decode().partition(";tax=")[2].rstrip(";"), len(letters.strip()))
            yield b"".join(out)
    packed(blocks(), folder / f"{name}.fa.gz", threads)
    plain.unlink()
    entry = {**describe(folder / f"{name}.fa.gz"), "region": name, "forward": pair.forward, "reverse": pair.reverse,
             "shortest": pair.shortest, "longest": pair.longest, **counts.summary(),
             "middle_99_percent": counts.span((0.005, 0.995)), "command": record["command"], **ended}
    return tried(programs, folder, entry, some, threads, ranks)


def _that_end_before(programs: Programs, folder: Path, pair: Pair, plain: Path, threads: int, check: Callable[[], None]) -> dict:
    """Adds to a cut the sequences that end before a reverse primer at the very end of the gene, or in it: whoever read them with that very
    primer has cut it off. They have the whole region when they have the letters right before that place; what they have behind those
    is cut off. Returns what reference.json says of it."""
    begun, one_other = folder / "begun.fa", []
    record = programs("cut the sequences that end before the primer", folder, "cutadapt", *(
        part for errors in ERRORS for part in ("-g", f"{pair.forward};e={errors}")), *CUT, "--minimum-length", pair.shortest,
        "--maximum-length", pair.longest + len(pair.reverse), "-j", threads, "-o", begun.name, f"{WHOLE}.fa.gz")
    seen = pair.tail[:KEPT_OF_THE_TAIL]
    for place in range(len(seen)):
        one_other.append(seen[:place] + "." + seen[place + 1:])
    kept_letters, added = re.compile(f"(?=({'|'.join(one_other)}))".encode()), 0       # looked for at every letter
    have = {header for block in records(plain, check) for header, _ in block} if plain.stat().st_size else set()
    with plain.open("ab") as out:
        for block in records(begun, check) if begun.stat().st_size else ():
            for header, letters in block:
                letters = letters.strip()
                last = max((found.start() for found in kept_letters.finditer(letters)), default=None)
                if last is not None and header not in have and pair.shortest <= len(letters[:last + len(pair.tail)]) <= pair.longest:
                    out.write(b">%s\n%s\n" % (header, letters[:last + len(pair.tail)]))
                    added += 1
    begun.unlink()
    return {"ended_before_the_primer": {"sequences": added, "tail": pair.tail, "command": record["command"]}}


def some_of(path: Path, sequences: int) -> list[bytes]:
    """Sequences from all over a file of so many."""
    every, found, number = max(1, sequences // TRIED), [], 0
    for block in records(path):
        for header, letters in block:
            if number % every == 0 and len(found) < TRIED:
                found.append(b">%s\n%s\n" % (header, letters.strip()))
            number += 1
    return found


def tried(programs: Programs, folder: Path, entry: dict, some: list[bytes], threads: int, ranks: dict[str, str]) -> dict:
    """The entry of a file with what came of trying its names."""
    entry["tried"] = try_names(programs, folder, entry["file"], some, threads, ranks)
    entry["sintax_mb"] = max(entry["sintax_mb"], entry["tried"]["peak_mb"])
    return entry


def try_names(programs: Programs, folder: Path, database: str, some: list[bytes], threads: int, called: dict[str, str]) -> dict:
    """Names some sequences of the reference with the reference itself. A conversion that shifts or loses ranks shows
    here: their own genus must come back, or none, when the genus cannot be told by these letters."""
    asked, answers = folder / ".tried.fa", folder / ".tried.tsv"
    asked.write_bytes(b"".join(some))
    record = programs("try the reference", folder, "vsearch", "--sintax", asked.name, "--db", database, "--sintax_cutoff",
                      "0.8", "--sintax_random", "--randseed", 1, "--threads", threads, "--tabbedout", answers.name)
    ranks, genus = re.compile(r"(?:^|,)([a-z]):([^,]*)"), next((letter for letter, rank in called.items() if rank == "genus"), "")
    found = Counter()
    for line in answers.read_text("utf-8").splitlines():
        header, _, _, named = (line + "\t\t\t").split("\t")[:4]
        own = dict(ranks.findall(header.partition(";tax=")[2].rstrip(";")))
        got = dict(ranks.findall(named))
        if genus in own:
            # The genus alone is not enough: two families can hold a genus of one name, and the answer would be
            # taken for the sequence's own. SINTAX cuts its answer where its support ends, so a rank it does not
            # name at all says nothing either way.
            same = all(name == own[letter] for letter, name in got.items() if letter in own)
            found["none" if genus not in got else "own" if same else "another"] += 1
    asked.unlink()
    answers.unlink()
    if found["another"] > found["own"]:
        raise GenusError("The names do not come back: of {count} sequences of the reference {wrong} got another genus than their own",
                         count=sum(found.values()), wrong=found["another"])
    return {"sequences": len(some), "own_genus": found["own"], "no_genus": found["none"], "another_genus": found["another"],
            "seconds": record["seconds"], "peak_mb": record["peak_mb"]}


def describe(path: Path) -> dict:
    return {"file": path.name, "sha256": sha256_file(path), "size_bytes": path.stat().st_size}


# --- packages ------------------------------------------------------------------------------------------------------

def of_this_gene(pair: Pair, gene: str) -> None:
    if pair.gene != gene:
        raise GenusError("These primers copy the {gene}, and the reference is of the {other}", gene=pair.gene, other=gene)


def prepare(programs: Programs, source: Path, references: Path, reference_id: str, about: dict, pairs: list[Pair], *,
            table: Path | None = None, fields: str = "", gene: str = "", threads: int = 4, check: Callable[[], None] = lambda: None,
            say: Callable[[Text, float | None], None] = lambda text, share: None) -> Path:
    """Makes <references>/<id>. `about`: name, version, source, licence, all four, and a citation if there is one. `gene`: for a
    database that does not say it itself. The package appears whole or not at all."""
    if not all(str(about.get(key) or "").strip() for key in ("name", "version", "source", "licence")):
        raise GenusError("The name, the version, the source and the licence of the database are needed: papers cite them")
    if not ID.fullmatch(reference_id):
        raise GenusError("The short name of a reference has Latin letters, digits and . _ - (up to 64)")
    target = references / reference_id
    with _alone(references):
        if target.exists():
            raise GenusError("There is a reference {name} already; choose another short name", name=reference_id)
        say(Text("Reading the headers…"), None)
        inputs = [path for path in (source, table) if path]
        before = [(path.stat().st_size, path.stat().st_mtime_ns) for path in inputs]
        with _or_damaged(source, check):
            form = recognise(first_headers(source), read_table(table) if table else None, fields, gene)
        for pair in pairs:
            of_this_gene(pair, form.gene)
        staging = references / f".{reference_id}.preparing-{uuid.uuid4().hex[:8]}"
        staging.mkdir()
        try:
            whole = staging / f"{WHOLE}.fa.gz"
            with _or_damaged(source, check):
                counts = convert(source, form, whole, threads, check, lambda share: say(Text("Converting the database…"), share))
            files, ranks = {WHOLE: {**describe(whole), **counts}}, {letter: rank for letter, rank in form.ranks.items() if rank in counts["named"]}
            if form.gene == "ITS":      # it is compared whole, so the names are tried here and not with a cut
                say(Text("Trying the names of the reference…"), None)
                tried(programs, staging, files[WHOLE], some_of(whole, counts["sequences"]), threads, ranks)
            for pair in pairs if form.gene != "ITS" else ():
                if used({"files": files}, pair) == WHOLE:
                    name = cut_name(files, pair)
                    say(Text("Cutting the reference to the region {region}…", region=name), None)
                    files[name] = cut(programs, staging, pair, name, threads, check, ranks)
            check()
            # The table of names was read into memory at the beginning and the database converted after it: a file
            # changed meanwhile would be pinned here by what it is now, and the reference made of what it was.
            if before != [(path.stat().st_size, path.stat().st_mtime_ns) for path in inputs]:
                raise GenusError("The database or its table of names changed while the reference was being prepared; begin again")
            notes = form.notes + no_names(form.fillers)
            if left_out := counts.get("nameless_left_out"):
                notes.append(f"{left_out} sequences are called a fungus and nothing more, or not even that. They are left out: they name nothing, and "
                             "take votes from the names of their neighbours.")
            manifest = {"schema_version": SCHEMA, "kind": KIND, "id": reference_id, "gene": form.gene, "ranks": ranks,
                        **{key: str(about.get(key) or "").strip() for key in ("name", "version", "source", "licence", "citation")},
                        "input": [describe(path) for path in inputs],
                        "form": {"name": str(form.name), "fields": form.fields, "notes": notes,
                                 "renamed": {clean[1:]: name for clean, name in form.renamed.items() if clean[1:] != name}},
                        "prepared_utc": datetime.now(timezone.utc).isoformat(), "program": f"{NAME} {display_version()}",
                        "tools": programs.packages, "files": files}
            (staging / "reference.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            for path in staging.iterdir():
                with path.open("r+b") as stream:
                    os.fsync(stream.fileno())
            os.rename(staging, target)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    return target


def no_names(fillers: Counter) -> list[str]:
    """What reference.json says of the names that are none. PR2 has twelve thousand of them, all made in a few ways."""
    if len(fillers) <= LISTED:
        return [f"«{name}» stands where there is no name; it is left out." for name in sorted(fillers)]
    some = sorted(fillers, key=lambda name: (-fillers[name], name))[:LISTED]
    return [f"{len(fillers)} names stand where there is no name; they are left out. Some of them: {', '.join(some)}."]


def add_cut(programs: Programs, folder: Path, pair: Pair, *, threads: int = 4,
            check: Callable[[], None] = lambda: None) -> dict:
    """Cuts a ready reference for one more pair."""
    with _alone(folder.parent):
        manifest = load(folder)
        of_this_gene(pair, manifest["gene"])
        if pair.gene == "ITS":
            raise GenusError("A reference of the ITS is not cut for primers: its sequences are compared whole")
        if used(manifest, pair) != WHOLE:
            raise GenusError("The reference {name} is cut for these primers already", name=folder.name)
        verify(folder, manifest, WHOLE)
        name = cut_name(manifest["files"], pair)
        work = folder / f".cutting-{uuid.uuid4().hex[:8]}"
        work.mkdir()
        try:
            os.link(folder / f"{WHOLE}.fa.gz", work / f"{WHOLE}.fa.gz")
            manifest["files"][name] = cut(programs, work, pair, name, threads, check, manifest["ranks"])
            check()
            os.rename(work / f"{name}.fa.gz", folder / f"{name}.fa.gz")
            from metapool.runtime.store import atomic_json
            atomic_json(folder / "reference.json", manifest)
        finally:
            shutil.rmtree(work, ignore_errors=True)
    return manifest["files"][name]


@contextmanager
def _alone(references: Path) -> Iterator[None]:
    """One reference is made or cut at a time in a folder: two cuts at once would lose one of their entries in
    reference.json. What a killed one left is deleted here."""
    from metapool.runtime.store import JobError, exclusive_file
    references.mkdir(parents=True, exist_ok=True)
    with ExitStack() as held:
        try:
            held.enter_context(exclusive_file(references / ".lock"))
        except JobError:
            raise GenusError("Another reference is being prepared or cut just now. Wait until it is ready") from None
        for left in [*references.glob(".*.preparing-*"), *references.glob("*/.cutting-*")]:
            shutil.rmtree(left, ignore_errors=True)
        yield


def load(folder: Path) -> dict:
    manifest = json.loads((folder / "reference.json").read_text(encoding="utf-8"))
    if manifest.get("kind") != KIND or manifest.get("schema_version") not in (1, SCHEMA):
        raise GenusError("{name} is no reference of MetaGenus, or of a later version of it", name=folder.name)
    if manifest["schema_version"] == 1:
        named = manifest["files"][WHOLE]["named"]
        manifest.update(schema_version=SCHEMA, gene="16S", ranks={letter: rank for letter, rank in RANKS.items() if rank in named})
    # from the highest down, whatever their order in the file: a later cut writes the file anew, by the alphabet
    manifest["ranks"] = {letter: manifest["ranks"][letter] for letter in PR2_RANKS if letter in manifest["ranks"]}
    return manifest


def only_fungi(manifest: dict) -> Text | None:
    """What is said of a reference of the ITS that has nothing else: the nearest to the ITS of a plant is then a fungus."""
    if manifest["gene"] == "ITS" and set(manifest["files"][WHOLE]["domains"]) == {"Fungi"}:
        return Text("The reference {name} has only fungi: a plant or an animal in the samples will be called a fungus. UNITE gives out a "
                    "file with all eukaryotes too", name=manifest["id"])
    return None


def used(manifest: dict, pair: Pair) -> str:
    """The file of a package for a pair: its region's cut, or one made with the same primers; without one the whole genes.

    «custom» is no region: a reference prepared with primers of the user's own is called so, whatever they are, so their
    letters say which pair it is. And a cut has the sequences of its own lengths only, so
    it is of no use where shorter or longer ones are kept; of several that serve the narrowest is taken. The ITS is never cut."""
    serve = {name: entry["longest"] - entry["shortest"] for name, entry in manifest["files"].items()
             if name != WHOLE and entry["shortest"] <= pair.shortest and pair.longest <= entry["longest"] and (
                 name == pair.cut_as != CUSTOM or (entry["forward"], entry["reverse"]) == (pair.forward, pair.reverse))}
    return min(serve, key=lambda name: (serve[name], name), default=WHOLE)


def cut_name(files: dict, pair: Pair) -> str:
    """The name of a new cut: its region; for primers of the user's own their letters; with the lengths when there is one of
    that name already, for others."""
    letters = f"{pair.forward}-{pair.reverse}"
    names = [*([pair.cut_as] if pair.region != CUSTOM else []), letters, f"{letters}-{pair.shortest}-{pair.longest}"]
    return next(name for name in names if name not in files)


def verify(folder: Path, manifest: dict, name: str) -> Path:
    entry = manifest["files"][name]
    path = folder / entry["file"]
    if not path.is_file() or path.stat().st_size != entry["size_bytes"] or sha256_file(path) != entry["sha256"]:
        raise GenusError("The reference {name} is damaged: {file} is not what it was when it was made. Prepare it again",
                         name=folder.name, file=entry["file"])
    return path


def listed(references: Path) -> list[dict]:
    """The packages of a folder; a damaged one does not hide the others."""
    found = []
    for folder in sorted(references.iterdir()) if references.is_dir() else []:
        if folder.name.startswith("."):
            continue
        try:
            found.append(load(folder))
        except (OSError, ValueError, AttributeError, GenusError):
            continue
    return found


SILVA_FILE = re.compile(r"SILVA_([\d.]+)_(SSU|LSU)(Ref|Parc)(_NR99|_NR90)?_", re.IGNORECASE)
PR2_FILE = re.compile(r"pr2_version_([\d.]+)_SSU_", re.IGNORECASE)
UNITE_FILE = re.compile(r"utax_reference_dataset(_all)?(_\w+?)?_(\d\d)\.(\d\d)\.(\d{4})\.", re.IGNORECASE)
UNITE_DOI = {("all", "2026-11-20"): "10.15156/BIO/3671846", ("fungi", "2026-11-20"): "10.15156/BIO/3671845"}   # every release has its own


def suggest(path: Path, table: Path | None = None, language: str = "en") -> dict:
    """What the window can fill in when a file is chosen: the form of its headers and its gene, and for the files of SILVA, PR2 and UNITE
    what these say about themselves."""
    headers = first_headers(path)
    try:
        form = recognise(headers, read_table(table) if table else None)
        found = {"form": form.name.shown(language), "problem": "", "gene": form.gene}
    except GenusError as error:
        form, found = None, {"form": "", "problem": error.shown(language), "gene": ""}
    silva = SILVA_FILE.match(path.name)
    if silva and form and str(form.name).startswith("SILVA"):
        version = silva[1].replace("_", ".")
        kind = f"{silva[2].upper()} Ref" + (" NR 99" if silva[4] else "")
        found.update(id=f"silva-{version}", name=f"SILVA {kind}", version=version, licence="CC BY 4.0",
                     source="https://www.arb-silva.de",
                     citation="Quast C, et al. (2013) The SILVA ribosomal RNA gene database project: improved data processing and "
                              "web-based tools. Nucleic Acids Research 41:D590-D596. doi:10.1093/nar/gks1219")
    pr2, unite = PR2_FILE.match(path.name), UNITE_FILE.match(path.name)
    if pr2 and form and form.ranks is PR2_RANKS:
        found.update(id=f"pr2-{pr2[1]}", name="PR2 SSU", version=pr2[1], licence="MIT", source="https://github.com/pr2database/pr2database",
                     citation="Guillou L, et al. (2013) The Protist Ribosomal Reference database (PR2): a catalog of unicellular eukaryote Small "
                              "Sub-Unit rRNA sequences with curated taxonomy. Nucleic Acids Research 41:D597-D604. doi:10.1093/nar/gks1160")
    if unite and form and form.gene == "ITS":
        whose, date = ("all eukaryotes", "all") if unite[1] else ("fungi", "fungi"), "-".join(reversed(unite.groups()[2:]))
        doi = UNITE_DOI.get((whose[1], date), "")
        found.update(id=f"unite-{whose[1]}-{date}", name=f"UNITE, {whose[0]}", version=date, licence="CC BY 4.0", source="https://unite.ut.ee",
                     citation="Abarenkov K, et al. (2024) The UNITE database for molecular identification and taxonomic communication of fungi and "
                              "other eukaryotes: sequences, taxa and classifications reconsidered. Nucleic Acids Research 52:D791-D797. "
                              f"doi:10.1093/nar/gkad1039. The release for {whose[0]} of {date}" + (f", doi:{doi}" if doi else ""))
    return {**found, "headers": headers[:3]}
