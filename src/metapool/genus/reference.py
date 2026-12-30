"""Reference packages: a 16S database the user downloaded, as VSEARCH's SINTAX reads it.

    <references>/<id>/reference.json   what it is, where it came from, how it was read, the SHA-256 of every file
                      whole.fa.gz      every sequence: >accession;tax=d:Bacteria,p:Bacillota,…;
                      V3-V4.fa.gz      only the letters between the primers of a pair, one file per region

Databases write the place of a sequence in their own ways and change them from one release to the next. A guess gives
names that look right and are wrong, so nothing is guessed: a known form is recognised by its headers and every header
of the file must keep to it; for any other the user says what the fields are. MetaGenus downloads nothing.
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
from metapool.genus.primers import CUSTOM, IUPAC, Pair, reverse_complement
from metapool.genus.tools import Programs
from metapool.genus.words import GenusError, Text

SCHEMA = 1
KIND = "metagenus-reference"
WHOLE = "whole"
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
RANKS = {"d": "domain", "k": "kingdom", "p": "phylum", "c": "class", "o": "order", "f": "family", "g": "genus",
         "s": "species"}
NOT_READ = "-"  # a field of a path that is no rank
# What databases write where there is no name; SINTAX would take it for one. SILVA 144 has three spellings of the first.
FILLER = re.compile(r"incertae[ _-]sedis\??|uncultured( \w+)?|unidentified( \w+)?|unclassified( .*)?|unknown( \w+)?|"
                    r"metagenome|ambiguous[ _]taxa|unassigned", re.IGNORECASE)
# How many errors a primer may have in a sequence of the database, as a share of its letters. Each is a search of its own and the
# best of what they find is taken: cutadapt takes the first place that fits, not the best one, and looked for with 0.2 alone the
# primers of V3-V4 were found too early in 32,000 sequences of SILVA 144 that have them letter for letter; 70 genera were lost.
ERRORS = ("0", "0.1", "0.2")
CUT = ("-O", "15", "--discard-untrimmed")
TRIED = 200  # sequences of a cut that are named with the cut itself, to see that the names come through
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
    """How a database writes where a sequence belongs. `read` gives (accession, SINTAX's list of ranks) of a header."""

    def __init__(self, name: Text, fields: str, notes: list[str], split: Callable[[str], tuple[str, list[tuple[str, str]]]]):
        self.name, self.fields, self.notes = name, fields, notes
        self._split, self._known = split, {}
        self.fillers, self.renamed = Counter(), {}

    def read(self, header: str) -> tuple[str, str]:
        try:
            accession, places = self._split(header)
            if not accession or not places:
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
            order = "dkpcofgs".find(letter)
            if order <= last:
                raise Unfit
            last, name = order, name.strip()
            if FILLER.fullmatch(name):
                self.fillers[name] += 1
            elif name:
                clean = re.sub("[,;]", " ", name)  # the two characters SINTAX cannot have in a name
                if self.renamed.setdefault(letter + clean, name) != name:
                    raise RuntimeError(f"Two names of the database would become one: {name}, {self.renamed[letter + clean]}")
                found.append(f"{letter}:{clean}")
        if not found or found[0][0] != "d":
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


def _prefixed(table: dict[str, str] | None):
    """`d__Bacteria;p__Bacillota;…`, in the header (GTDB) or in a table beside the sequences (Greengenes2, QIIME)."""
    def split(header: str):
        accession, _, path = header.partition(" ")
        if table is not None:
            path = table.get(accession)
            if path is None:
                raise GenusError("The table of names has no line for the sequence {accession}", accession=accession)
        path = re.sub(r"\s+\[\w+=.*$", "", path)  # GTDB: [locus_tag=…] [location=…]
        places = [re.fullmatch(r"([dkpcofgs])__(.*)", field.strip()) for field in path.strip().rstrip(";").split(";")]
        if not all(places):
            raise Unfit
        places = [(place[1], place[2]) for place in places]
        if places[0][0] == "k":  # older releases call the domain a kingdom
            places[0] = ("d", places[0][1])
        return accession, places
    return split


def _sintax(header: str):
    accession, _, path = header.partition(";tax=")
    if not accession.split():
        raise Unfit
    places = [field.partition(":") for field in path.split(";")[0].split(",") if field]
    return accession.split()[0], [(letter.strip(), name) for letter, _, name in places]


def _named_fields(fields: str, table: dict[str, str] | None):
    """What the user says: a letter for every field between the semicolons, - for one that is not to be read."""
    def split(header: str):
        accession, _, path = header.partition(" ")
        path = path if table is None else table.get(accession, "")
        names = path.strip().rstrip(";").split(";")
        if len(names) != len(fields):
            raise Unfit
        return accession, [(letter, name) for letter, name in zip(fields, names) if letter != NOT_READ]
    return split


def recognise(headers: list[str], table: dict[str, str] | None = None, fields: str = "") -> Form:
    """The form of a database by its first headers. Raises with the headers themselves when it is not a known one."""
    if fields:
        if not re.fullmatch(r"d[kpcofgs-]*", fields) or fields.replace(NOT_READ, "") != "".join(
                letter for letter in RANKS if letter in fields):
            raise GenusError("The fields are named by letters in the order of the ranks: d k p c o f g s, d first, and - for a "
                             "field that is no rank")
        return Form(Text("fields {fields}", fields=fields), fields, [], _named_fields(fields, table))
    if table is not None or all(re.match(r"\S+ [dk]__", header) for header in headers):
        return Form(Text("ranks marked d__, p__, …"), "", [], _prefixed(table))
    if all(";tax=" in header for header in headers):
        return Form(Text("SINTAX"), "", [], _sintax)
    silva = [re.fullmatch(r"\S+\.\d+\.\d+ (Bacteria|Archaea|Eukaryota)(;.*)", header) for header in headers]
    if all(silva):
        counts = Counter(len(header.split(";")) for header, found in zip(headers, silva) if found[1] != "Eukaryota")
        if set(counts) == {8}:
            return Form(Text("SILVA, since release 144"), "dkpcofg" + NOT_READ, [
                "The last field is the name its depositor gave the organism; SILVA does not check it, and it is left out."],
                _silva("dkpcofg" + NOT_READ))
        if counts and max(counts) == 7:
            return Form(Text("SILVA, before release 144"), "dpcofg" + NOT_READ, [
                "The last field is the name its depositor gave the organism; SILVA does not check it, and it is left out."],
                _silva("dpcofg" + NOT_READ))
    raise GenusError("MetaGenus does not know how this database writes where a sequence belongs. It knows SILVA's own FASTA, ranks "
                     "marked d__, p__… (GTDB; Greengenes2 with its table of names) and SINTAX. For another one name the fields. The "
                     "first header: {header}", header=headers[0][:200] if headers else "")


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

    def __init__(self):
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
            for place in tax.split(","):
                named[place[0]] += count
                names.setdefault(place[0], set()).add(tax[:tax.index(place) + len(place)])
                if place[0] == "d":
                    self.domains[place[2:]] += count
        return {"sequences": self.sequences, "letters": self.letters, "domains": dict(self.domains.most_common()),
                "named": {RANKS[letter]: named[letter] for letter in RANKS if named[letter]},
                "different_names": {RANKS[letter]: len(names[letter]) for letter in RANKS if letter in names},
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
    counts, seen = Counts(), set()

    def blocks():
        for block in records(source, check, progress):
            out = []
            for header, body in block:
                accession, tax = form.read(header.decode("utf-8", "replace").strip())
                letters = body.translate(_TO_DNA, b"\r\n \t")
                if not letters or letters.translate(None, _LETTERS) or accession in seen:
                    raise GenusError("The sequence {accession} is empty, is there twice, or has other characters than the letters of "
                                     "DNA and RNA. Take the file of the database that is not aligned", accession=accession)
                seen.add(accession)
                counts.add(tax, len(letters))
                out.append(b">%s;tax=%s;\n%s\n" % (accession.encode(), tax.encode(), letters))
            yield b"".join(out)
    packed(blocks(), target, threads)
    return counts.summary()


def cut(programs: Programs, folder: Path, pair: Pair, name: str, threads: int, check: Callable[[], None]) -> dict:
    """<name>.fa.gz: of every sequence of whole.fa.gz the letters between the primers; one without both is left out.
    Returns the entry of reference.json."""
    plain, last = folder / f"{name}.fa", reverse_complement(pair.reverse)
    searches = [part for errors in ERRORS for part in ("-g", f"{pair.forward};e={errors}...{last};e={errors}")]
    record = programs("cut the reference", folder, "cutadapt", *searches, *CUT, "--minimum-length", pair.shortest, "--maximum-length",
                      pair.longest, "-j", threads, "-o", plain.name, f"{WHOLE}.fa.gz")
    if not plain.stat().st_size:
        raise GenusError("No sequence of the database has both primers, {forward} and {reverse}: there is nothing to cut out",
                         forward=pair.forward, reverse=pair.reverse)
    counts, some = Counts(), []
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
             "middle_99_percent": counts.span((0.005, 0.995)), "command": record["command"]}
    entry["tried"] = try_names(programs, folder, f"{name}.fa.gz", some, threads)
    entry["sintax_mb"] = max(entry["sintax_mb"], entry["tried"]["peak_mb"])
    return entry


def try_names(programs: Programs, folder: Path, database: str, some: list[bytes], threads: int) -> dict:
    """Names some sequences of the reference with the reference itself. A conversion that shifts or loses ranks shows
    here: their own genus must come back, or none, when the genus cannot be told by these letters."""
    asked, answers = folder / ".tried.fa", folder / ".tried.tsv"
    asked.write_bytes(b"".join(some))
    record = programs("try the reference", folder, "vsearch", "--sintax", asked.name, "--db", database, "--sintax_cutoff",
                      "0.8", "--sintax_random", "--randseed", 1, "--threads", threads, "--tabbedout", answers.name)
    ranks = re.compile(r"(?:^|,)([a-z]):([^,]*)")
    found = Counter()
    for line in answers.read_text("utf-8").splitlines():
        header, _, _, named = (line + "\t\t\t").split("\t")[:4]
        own = dict(ranks.findall(header.partition(";tax=")[2].rstrip(";")))
        got = dict(ranks.findall(named))
        if "g" in own:
            # The genus alone is not enough: two families can hold a genus of one name, and the answer would be
            # taken for the sequence's own. SINTAX cuts its answer where its support ends, so a rank it does not
            # name at all says nothing either way.
            same = all(name == own[letter] for letter, name in got.items() if letter in own)
            found["none" if "g" not in got else "own" if same else "another"] += 1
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

def prepare(programs: Programs, source: Path, references: Path, reference_id: str, about: dict, pairs: list[Pair], *,
            table: Path | None = None, fields: str = "", threads: int = 4, check: Callable[[], None] = lambda: None,
            say: Callable[[Text, float | None], None] = lambda text, share: None) -> Path:
    """Makes <references>/<id>. `about`: name, version, source, licence, all four, and a citation if there is one.
    The package appears whole or not at all."""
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
            form = recognise(first_headers(source), read_table(table) if table else None, fields)
        staging = references / f".{reference_id}.preparing-{uuid.uuid4().hex[:8]}"
        staging.mkdir()
        try:
            whole = staging / f"{WHOLE}.fa.gz"
            with _or_damaged(source, check):
                counts = convert(source, form, whole, threads, check, lambda share: say(Text("Converting the database…"), share))
            files = {WHOLE: {**describe(whole), **counts}}
            for pair in pairs:
                if used({"files": files}, pair) == WHOLE:
                    name = cut_name(files, pair)
                    say(Text("Cutting the reference to the region {region}…", region=name), None)
                    files[name] = cut(programs, staging, pair, name, threads, check)
            check()
            # The table of names was read into memory at the beginning and the database converted after it: a file
            # changed meanwhile would be pinned here by what it is now, and the reference made of what it was.
            if before != [(path.stat().st_size, path.stat().st_mtime_ns) for path in inputs]:
                raise GenusError("The database or its table of names changed while the reference was being prepared; begin again")
            notes = form.notes + [f"«{name}» stands where there is no name; it is left out." for name in sorted(form.fillers)]
            manifest = {"schema_version": SCHEMA, "kind": KIND, "id": reference_id,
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


def add_cut(programs: Programs, folder: Path, pair: Pair, *, threads: int = 4,
            check: Callable[[], None] = lambda: None) -> dict:
    """Cuts a ready reference for one more pair."""
    with _alone(folder.parent):
        manifest = load(folder)
        if used(manifest, pair) != WHOLE:
            raise GenusError("The reference {name} is cut for these primers already", name=folder.name)
        verify(folder, manifest, WHOLE)
        name = cut_name(manifest["files"], pair)
        work = folder / f".cutting-{uuid.uuid4().hex[:8]}"
        work.mkdir()
        try:
            os.link(folder / f"{WHOLE}.fa.gz", work / f"{WHOLE}.fa.gz")
            manifest["files"][name] = cut(programs, work, pair, name, threads, check)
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
    if manifest.get("kind") != KIND or manifest.get("schema_version") != SCHEMA:
        raise GenusError("{name} is no reference of MetaGenus, or of a later version of it", name=folder.name)
    return manifest


def used(manifest: dict, pair: Pair) -> str:
    """The file of a package for a pair: its region's cut, or one made with the same primers; without one the whole genes.

    «custom» is no region: a reference prepared with primers of the user's own is called so, whatever they are, so their
    letters say which pair it is. And a cut has the sequences of its own lengths only, so
    it is of no use where shorter or longer ones are kept; of several that serve the narrowest is taken."""
    serve = {name: entry["longest"] - entry["shortest"] for name, entry in manifest["files"].items()
             if name != WHOLE and entry["shortest"] <= pair.shortest and pair.longest <= entry["longest"] and (
                 name == pair.region != CUSTOM or (entry["forward"], entry["reverse"]) == (pair.forward, pair.reverse))}
    return min(serve, key=lambda name: (serve[name], name), default=WHOLE)


def cut_name(files: dict, pair: Pair) -> str:
    """The name of a new cut: its region; for primers of the user's own their letters; with the lengths when there is one of
    that name already, for others."""
    letters = f"{pair.forward}-{pair.reverse}"
    names = [*([pair.region] if pair.region != CUSTOM else []), letters, f"{letters}-{pair.shortest}-{pair.longest}"]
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


def suggest(path: Path, table: Path | None = None, language: str = "en") -> dict:
    """What the window can fill in when a file is chosen: the form of its headers, and for SILVA's own file what SILVA says
    about itself."""
    headers = first_headers(path)
    try:
        form = recognise(headers, read_table(table) if table else None)
        found = {"form": form.name.shown(language), "problem": ""}
    except GenusError as error:
        form, found = None, {"form": "", "problem": error.shown(language)}
    silva = SILVA_FILE.match(path.name)
    if silva and form and str(form.name).startswith("SILVA"):
        version = silva[1].replace("_", ".")
        kind = f"{silva[2].upper()} Ref" + (" NR 99" if silva[4] else "")
        found.update(id=f"silva-{version}", name=f"SILVA {kind}", version=version, licence="CC BY 4.0",
                     source="https://www.arb-silva.de",
                     citation="Quast C, et al. (2013) The SILVA ribosomal RNA gene database project: improved data processing and "
                              "web-based tools. Nucleic Acids Research 41:D590-D596. doi:10.1093/nar/gks1219")
    return {**found, "headers": headers[:3]}
