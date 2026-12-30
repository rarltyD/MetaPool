from pathlib import Path
import io
import os
import re
from typing import Callable

from metapool import kaiju_pins
from metapool.core.models import KaijuProfile
from metapool.platform.process import ProcessRunner, engine_path
from .registry import EngineError, EnginePin
from .output import parse_results

# The Greedy frontier patchset and the protocol its worker prints for --protocol.
# v3 answers A/B/T with interval rows only and lists occurrences on request (L);
# it has the --session transport. Builds v1 and v2 (every occurrence in each
# answer; v2 added sessions) are no longer used.
LISTING_PATCHSET = "global-search-greedy-frontier-v3"
# v4 answers every request as v3, byte for byte, with the same session ready line; its
# --session takes a thread count and answers the waiting requests in batches, in threads.
THREADED_PATCHSET = "global-search-greedy-frontier-v4"
# v5 answers every request as v4 (v3), byte for byte; a thread searches the suffix shared by
# consecutive B words once, and `--session INDEX [THREADS] --prefetch NEXT` reads NEXT into the page
# cache once INDEX is loaded.
PREFETCH_PATCHSET = "global-search-greedy-frontier-v5"
# v6 answers every request as v5 (v3), byte for byte, over the index read in place: the patched
# readIndexes maps the part's .fmi and populates the mapping; its --prefetch keeps the part's own pages.
IN_PLACE_PATCHSET = "global-search-greedy-frontier-v6"
# v7 answers as v6; a listing also finds the places that lie on the checkpoint kaiju-mkbwt leaves out of an index
# whose sequence count is a multiple of 32 (plain Kaiju and the builds before it give them as places in protein 0).
LAST_CHECKPOINT_PATCHSET = "global-search-greedy-frontier-v7"
PREFETCH_PATCHSETS = (LAST_CHECKPOINT_PATCHSET, IN_PLACE_PATCHSET, PREFETCH_PATCHSET)
THREADED_PATCHSETS = (*PREFETCH_PATCHSETS, THREADED_PATCHSET)
LISTING_PATCHSETS = (*THREADED_PATCHSETS, LISTING_PATCHSET)
GREEDY_FRONTIER_PROTOCOLS = {LISTING_PATCHSET: "kaiju-greedy-frontier-v3",
                             THREADED_PATCHSET: "kaiju-greedy-frontier-v4",
                             PREFETCH_PATCHSET: "kaiju-greedy-frontier-v5",
                             IN_PLACE_PATCHSET: "kaiju-greedy-frontier-v6",
                             LAST_CHECKPOINT_PATCHSET: "kaiju-greedy-frontier-v7"}
GREEDY_FRONTIER_BUILDS = (kaiju_pins.GREEDY_FRONTIER_BUILD, *kaiju_pins.GREEDY_FRONTIER_V7_EARLIER_BUILDS,
                          kaiju_pins.GREEDY_FRONTIER_V6_BUILD, kaiju_pins.GREEDY_FRONTIER_V5_BUILD,
                          kaiju_pins.GREEDY_FRONTIER_V4_BUILD, kaiju_pins.GREEDY_FRONTIER_V3_BUILD)  # the newest first
# Older runtimes may still pin these: they connect, without Greedy over parts.
REMOVED_GREEDY_BUILDS = kaiju_pins.REMOVED_GREEDY_BUILDS
# MEM v2 (docs/mem_v2_design.md): -W pass 1 lengths, -Q pass 2 listing. v2 of the patchset
# keeps both and adds -Y with -W, the single pass (each part lists its own longest matches).
MEM_V2_PATCHSET = kaiju_pins.MEM_LENGTHS_V1_PATCHSET
MEM_SINGLE_PASS_PATCHSET = kaiju_pins.MEM_LENGTHS_V2_PATCHSET
# v3 of the patchset answers as v2 (its -W, -Q and -Y rows, byte for byte) over the index read in place.
MEM_IN_PLACE_PATCHSET = kaiju_pins.MEM_LENGTHS_V3_PATCHSET
MEM_LAST_CHECKPOINT_PATCHSET = kaiju_pins.MEM_LENGTHS_PATCHSET  # v4, v3's answers and the last checkpoint
MEM_SINGLE_PASS_PATCHSETS = (MEM_LAST_CHECKPOINT_PATCHSET, MEM_IN_PLACE_PATCHSET, MEM_SINGLE_PASS_PATCHSET)
MEM_V2_PATCHSETS = (*MEM_SINGLE_PASS_PATCHSETS, MEM_V2_PATCHSET)
MEM_V2_BUILDS = (kaiju_pins.MEM_LENGTHS_BUILD, *kaiju_pins.MEM_LENGTHS_V4_EARLIER_BUILDS, kaiju_pins.MEM_LENGTHS_V3_BUILD,
                 kaiju_pins.MEM_LENGTHS_V2_BUILD, kaiju_pins.MEM_LENGTHS_V1_BUILD)  # the newest first
# The builds whose readIndexes maps the index file instead of copying it.
IN_PLACE_PATCHSETS = (MEM_LAST_CHECKPOINT_PATCHSET, MEM_IN_PLACE_PATCHSET, LAST_CHECKPOINT_PATCHSET, IN_PLACE_PATCHSET)
# Patchsets with the --session transport and the ready line each one prints.
SESSION_READY_LINES = {patchset: b"R\tkaiju-greedy-frontier-v3-session\n"  # v4 to v7: the v3 session protocol
                       for patchset in LISTING_PATCHSETS}


def mem_patchset(engine: EnginePin) -> str:
    """The engine's own MEM v2 patchset (v1 or the single pass); anything else fails require()."""
    patchset = getattr(engine, "patchset", None)
    return patchset if patchset in MEM_V2_PATCHSETS else MEM_V2_PATCHSET


def mem_single_pass(engine: EnginePin) -> bool:
    """The engine runs MEM v2 in one pass per part (-W -Y; v3 and v4 too)."""
    return getattr(engine, "patchset", None) in MEM_SINGLE_PASS_PATCHSETS


def index_in_place(engine: EnginePin) -> bool:
    """The engine maps its part's index file and keeps no copy of it (since MEM v3 and frontier v6): the part's
    page cache is its index, so its own pages are never dropped while it searches."""
    return getattr(engine, "patchset", None) in IN_PLACE_PATCHSETS


def greedy_frontier_patchset(engine: EnginePin) -> str:
    """The engine's own frontier patchset; anything else fails require()."""
    patchset = getattr(engine, "patchset", None)
    if patchset in GREEDY_FRONTIER_PROTOCOLS:
        return patchset
    return LISTING_PATCHSET


class FrontierSession:
    """One part index loaded once; answers v1 request files one at a time."""

    def __init__(self, engine: EnginePin, session):
        self.engine, self.session = engine, session

    @property
    def load_seconds(self):
        return self.session.load_seconds

    def run(self, *, requests: str | Path, response: str | Path, max_bytes: int, max_line: int) -> None:
        request = Path(requests).read_bytes()
        fields = request.rstrip(b"\n").split(b"\t")
        if (not request.endswith(b"\n") or request.count(b"\n") != 1 or len(fields) < 3
                or not fields[1]):
            raise EngineError("Frontier session request must be one complete v1 request line")
        response = Path(response)
        with response.open("xb") as sink:
            self.session.exchange(request, b"Z\t" + fields[1] + b"\n", sink,
                                  max_bytes=max_bytes, max_line=max_line)

    def answer(self, request: bytes, *, max_bytes: int, max_line: int) -> bytes:
        """The same exchange as run(), in memory: no request or response file."""
        self.send(request)
        return self.receive(request, max_bytes=max_bytes, max_line=max_line)

    def send(self, request: bytes) -> None:
        """Pipelining: queue one in-memory request; receive() reads answers in order."""
        self.send_many([request])

    def send_many(self, requests: list[bytes]) -> None:
        for request in requests:
            self._terminator(request)
        self.session.send_many(requests)

    def receive(self, request: bytes, *, max_bytes: int, max_line: int) -> bytes:
        """The answer to `request`, the oldest request sent and not yet received."""
        sink = io.BytesIO()
        self.session.receive(self._terminator(request), sink, max_bytes=max_bytes, max_line=max_line)
        return sink.getvalue()

    @staticmethod
    def _terminator(request: bytes) -> bytes:
        fields = request.rstrip(b"\n").split(b"\t")
        if not request.endswith(b"\n") or request.count(b"\n") != 1 or len(fields) < 3 or not fields[1]:
            raise EngineError("Frontier session request must be one complete v1 request line")
        return b"Z\t" + fields[1] + b"\n"

    def close(self) -> None:
        self.session.close()
        self.engine.verify()

    def abort(self, error: BaseException | None = None) -> None:
        self.session.abort(error)


class KaijuAdapter:
    def __init__(self, engine: EnginePin, runner: ProcessRunner | None = None):
        self.engine = engine
        self.runner = runner or ProcessRunner()
        self._inspected = {}

    def inspect_engine(self, *,
                       required_greedy_frontier: bool = False,
                       required_mem_lengths: bool = False) -> dict:
        if required_mem_lengths:
            self.engine.require(index_format=self.engine.index_format, required_patchset=mem_patchset(self.engine))
            if self.engine.build_kind != "patched":
                raise EngineError("MEM v2 requires its explicitly patched engine")
        if required_greedy_frontier:
            if self.engine.version != kaiju_pins.VERSION or self.engine.upstream_commit != kaiju_pins.COMMIT:
                raise EngineError(f"Greedy frontier requires the audited Kaiju {kaiju_pins.VERSION} source commit")
            self.engine.require(index_format=self.engine.index_format,
                                required_patchset=greedy_frontier_patchset(self.engine))
            if self.engine.build_kind != "patched":
                raise EngineError("Greedy frontier requires its explicitly patched engine")
        if (self.engine.platform.startswith("windows") and os.name != "nt") or (
                self.engine.platform == "linux" and os.name == "nt"):
            raise EngineError("Engine platform requires another worker; WSL adapter is not implemented")
        # The binaries are hash-pinned and re-verified after every run, so their
        # CLI text cannot change within one adapter (one job): it is read once,
        # not for every 256-read Greedy chunk (2 processes each).
        key = (self.engine.manifest_hash,
               required_greedy_frontier, required_mem_lengths)
        if key in self._inspected:
            return dict(self._inspected[key])
        result = self.runner.capture([str(self.engine.executable("kaiju")), "-h"],
                                     cwd=self.engine.root)
        text = result.stdout + result.stderr
        if not re.search(r"Kaiju\s+" + re.escape(self.engine.version) + r"\b", text):
            raise EngineError("Actual Kaiju version differs from manifest")
        for marker in ("-a STRING", "-m INT", "-s INT", "-E FLOAT", "-j FILENAME", "-v"):
            if marker not in text:
                raise EngineError(f"Actual Kaiju CLI lacks {marker}")
        if required_mem_lengths:
            for flag in ("-W", "-Q") + (("-Y",) if mem_single_pass(self.engine) else ()):
                if not re.search(r"(?m)^\s*" + flag + r"\s+", text):
                    raise EngineError("Actual Kaiju CLI lacks required MEM v2 " + flag)
        if required_greedy_frontier:
            if not re.search(r"(?m)^\s*-P\s+", text):
                raise EngineError("Actual Kaiju CLI lacks required Greedy preparation -P")
            protocol = self.runner.capture([str(self.engine.executable("frontier")), "--protocol"],
                                           cwd=self.engine.root)
            if (protocol.returncode or protocol.stdout.strip()
                    != GREEDY_FRONTIER_PROTOCOLS[greedy_frontier_patchset(self.engine)]):
                raise EngineError("Actual Greedy frontier protocol differs from the pinned protocol")
        self._inspected[key] = {"build_id": self.engine.build_id, "version": self.engine.version,
                                "upstream_commit": self.engine.upstream_commit,
                                "build_kind": self.engine.build_kind, "patchset": self.engine.patchset,
                                "cli_checked": True, "equivalence_certified": False,
                                "mem_lengths_checked": required_mem_lengths,
                                "greedy_frontier_checked": required_greedy_frontier}
        return dict(self._inspected[key])

    def run_greedy_preparation(self, *, index: str | Path, nodes: str | Path,
                               reads: str | Path, output: str | Path, profile: KaijuProfile,
                               log_prefix: str | Path, reads2: str | Path | None = None,
                               timeout: float | None = None) -> None:
        """Export the native ordered parent queue and native lazy SEG regions."""
        if profile.mode != "greedy":
            raise EngineError("Greedy preparation requires a Greedy profile")
        self.inspect_engine(required_greedy_frontier=True)
        for path in [index, nodes, reads] + ([reads2] if reads2 is not None else []):
            if not Path(path).is_file():
                raise FileNotFoundError(path)
        output, log_prefix = Path(output), Path(log_prefix)
        if output.exists():
            raise EngineError("Greedy preparation output already exists")
        output.parent.mkdir(parents=True, exist_ok=True)
        log_prefix.parent.mkdir(parents=True, exist_ok=True)
        convert = lambda p: engine_path(p, self.engine.platform)
        command = [str(self.engine.executable("kaiju")), "-t", convert(nodes), "-f", convert(index),
                   "-i", convert(reads), "-o", convert(output), *profile.arguments(), "-P"]
        if reads2 is not None:
            command += ["-j", convert(reads2)]
        self.runner.run(command, cwd=self.engine.root, stdout=str(log_prefix) + ".stdout.log",
                        stderr=str(log_prefix) + ".stderr.log", timeout=timeout)
        self.engine.verify()
        if not output.is_file():
            raise EngineError("Kaiju returned without its native Greedy preparation")

    def run_frontier(self, *, index: str | Path, requests: str | Path, response: str | Path,
                     log_prefix: str | Path, timeout: float | None = None) -> None:
        """Run one complete native FMI request file; no classifier routing."""
        self.engine.require(index_format=self.engine.index_format,
                            required_patchset=greedy_frontier_patchset(self.engine))
        for path in (index, requests):
            if not Path(path).is_file():
                raise FileNotFoundError(path)
        response, log_prefix = Path(response), Path(log_prefix)
        if response.exists():
            raise EngineError("Frontier response already exists")
        response.parent.mkdir(parents=True, exist_ok=True)
        log_prefix.parent.mkdir(parents=True, exist_ok=True)
        convert = lambda p: engine_path(p, self.engine.platform)
        command = [str(self.engine.executable("frontier")), convert(index), convert(requests), convert(response)]
        self.runner.run(command, cwd=self.engine.root, stdout=str(log_prefix) + ".stdout.log",
                        stderr=str(log_prefix) + ".stderr.log", timeout=timeout)
        self.engine.verify()
        if not response.is_file():
            raise EngineError("Native frontier returned without a response")

    @property
    def frontier_sessions(self) -> bool:
        return self.engine.patchset in SESSION_READY_LINES

    @property
    def frontier_listing(self) -> bool:
        """v3 and later: interval-only A/B/T answers; occurrences only through L requests."""
        return self.engine.patchset in LISTING_PATCHSETS

    @property
    def frontier_threads(self) -> bool:
        """v4, v5 and v6: `--session INDEX THREADS` answers the waiting requests in threads."""
        return self.engine.patchset in THREADED_PATCHSETS

    @property
    def frontier_prefetch(self) -> bool:
        """v5 and v6: `--session INDEX THREADS --prefetch NEXT` reads the next part into the page cache."""
        return self.engine.patchset in PREFETCH_PATCHSETS

    @property
    def index_in_place(self) -> bool:
        """Frontier v6 and later, MEM v3 and later: the part's index is mapped, not copied (index_in_place above)."""
        return index_in_place(self.engine)

    def open_frontier_session(self, *, index: str | Path, log_prefix: str | Path,
                              timeout: float | None = None) -> FrontierSession:
        """Load one pinned part index once in a --session worker (frontier v3 and later)."""
        if not self.frontier_sessions:
            raise EngineError("Frontier sessions require the Greedy frontier engine (v3 or later)")
        self.engine.require(index_format=self.engine.index_format, required_patchset=self.engine.patchset)
        if not Path(index).is_file():
            raise FileNotFoundError(index)
        log_prefix = Path(log_prefix)
        log_prefix.parent.mkdir(parents=True, exist_ok=True)
        command = [str(self.engine.executable("frontier")), "--session",
                   engine_path(index, self.engine.platform)]
        session = self.runner.open_session(command, cwd=self.engine.root,
                                           ready=SESSION_READY_LINES[self.engine.patchset],
                                           stderr=str(log_prefix) + ".stderr.log", timeout=timeout)
        return FrontierSession(self.engine, session)

    def run_partition(self, *, index: str | Path, nodes: str | Path,
                      reads: str | Path, output: str | Path, profile: KaijuProfile,
                      log_prefix: str | Path, reads2: str | Path | None = None,
                      timeout: float | None = None,
                      mem_v2_pass: str | None = None) -> None:
        if mem_v2_pass is not None:
            # "lengths": pass 1 over the reads; "listing": reads is the request file; "single":
            # pass 1 that also lists each object's longest local matches (-W -Y, the v2 patchset).
            if mem_v2_pass not in ("lengths", "listing", "single") or profile.mode != "mem" \
                    or (mem_v2_pass == "listing" and reads2 is not None):
                raise EngineError("MEM v2 passes require a MEM profile and no other protocol")
            if mem_v2_pass == "single" and not mem_single_pass(self.engine):
                raise EngineError("The MEM single pass requires a lengths build of v2 or later")
            self.inspect_engine(required_mem_lengths=True)
        paths = [index, nodes, reads] + ([reads2] if reads2 is not None else [])
        for path in paths:
            if not Path(path).is_file():
                raise FileNotFoundError(path)
        output = Path(output)
        if output.exists():
            raise EngineError("Kaiju output already exists; refusing implicit replacement")
        output.parent.mkdir(parents=True, exist_ok=True)
        log_prefix = Path(log_prefix)
        log_prefix.parent.mkdir(parents=True, exist_ok=True)
        convert = lambda p: engine_path(p, self.engine.platform)
        command = [str(self.engine.executable("kaiju")), "-t", convert(nodes),
                   "-f", convert(index), "-i", convert(reads), "-o", convert(output)]
        if reads2 is not None:
            command += ["-j", convert(reads2)]
        command += profile.arguments()
        if mem_v2_pass is not None:
            command += {"lengths": ["-W"], "listing": ["-Q"], "single": ["-W", "-Y"]}[mem_v2_pass]
        self.runner.run(command, cwd=self.engine.root, stdout=str(log_prefix) + ".stdout.log",
                        stderr=str(log_prefix) + ".stderr.log", timeout=timeout)
        self.engine.verify()
        if not output.is_file():
            raise EngineError("Kaiju returned without producing its output")

    run_monolithic = run_partition

    parse_result = staticmethod(parse_results)

    def validate_database(self, package: str | Path):
        from metapool.database.catalog import DatabaseCatalog
        return DatabaseCatalog.pin(package, self.engine)

    def build_index(self, *, proteins: str | Path, prefix: str | Path,
                    log_prefix: str | Path, threads: int = 1,
                    allocation_bytes: int | None = None,
                    after_mkbwt: Callable[[], None] | None = None,
                    contents: tuple[int, int, int] | None = None) -> Path:
        """kaiju-mkbwt then kaiju-mkfmi. after_mkbwt runs between them: kaiju-mkfmi
        reads only .bwt and .sa, so the disk-saving build removes the part FASTA
        there (database/lean_build.py). contents: the FASTA's records, letters and the
        bytes of its names (counted here when not given), by which the size of each file
        is checked (neither program says when a write fails)."""
        from metapool.database.format import SHORTEST_BWT, bwt_length, check_bwt_and_sa, check_fmi  # it imports this package's registry
        if isinstance(threads, bool) or not isinstance(threads, int) or threads < 1 or not Path(proteins).is_file():
            raise ValueError("Builder requires protein FASTA and positive thread count")
        if contents is None:
            records = letters = names = 0
            with Path(proteins).open("rb") as stream:
                for line in stream:
                    if line.startswith(b">"):
                        records += 1
                        names += len((line[1:].split() or [b""])[0])
                    else:
                        letters += len(line.rstrip(b"\r\n"))
            contents = records, letters, names
        if bwt_length(*contents[:2]) < SHORTEST_BWT:
            raise EngineError(f"The proteins of {Path(proteins).name}, {contents[1]} letters in {contents[0]}, are too few for an index "
                              f"of Kaiju: with their separators it needs {SHORTEST_BWT} letters. Build the database in fewer parts, or of more proteins")
        if allocation_bytes is None:
            allocation_bytes = Path(proteins).stat().st_size + 10 * contents[0] + 20
        if isinstance(allocation_bytes, bool) or not isinstance(allocation_bytes, int) or allocation_bytes < 1:
            raise ValueError("Builder allocation hint must be a positive integer")
        prefix = Path(prefix)
        prefix.parent.mkdir(parents=True, exist_ok=True)
        for suffix in (".bwt", ".sa", ".fmi"):
            if Path(str(prefix) + suffix).exists():
                raise EngineError("Index prefix already exists")
        convert = lambda p: engine_path(p, self.engine.platform)
        log_prefix = Path(log_prefix)
        log_prefix.parent.mkdir(parents=True, exist_ok=True)
        # Upstream's file-byte default can underallocate for short headers:
        # readFasta needs padding=10 before/after each protein. -l sets only
        # the allocation size (millions of bytes), not the indexed records.
        self.runner.run([str(self.engine.executable("mkbwt")), "-a", "protein", "-n",
                         str(threads), "-l", f"{allocation_bytes / 1_000_000:.6f}",
                         "-o", convert(prefix), convert(proteins)],
                        cwd=self.engine.root, stdout=str(log_prefix) + ".mkbwt.stdout.log",
                        stderr=str(log_prefix) + ".mkbwt.stderr.log")
        check_bwt_and_sa(prefix, *contents)
        if after_mkbwt is not None:
            after_mkbwt()
        self.runner.run([str(self.engine.executable("mkfmi")), convert(prefix)],
                        cwd=self.engine.root, stdout=str(log_prefix) + ".mkfmi.stdout.log",
                        stderr=str(log_prefix) + ".mkfmi.stderr.log")
        self.engine.verify()
        index = Path(str(prefix) + ".fmi")
        if not index.is_file():
            raise EngineError("Builder did not produce an FMI index")
        check_fmi(index, *contents)
        # kaiju-mkfmi folds .bwt and .sa into the .fmi ("You can now delete ...");
        # Kaiju and MetaPool read only the .fmi. Keeping them would cost ~1.2 bytes
        # per letter (~156 GB for nr_euk).
        for suffix in (".bwt", ".sa"):
            Path(str(prefix) + suffix).unlink(missing_ok=True)
        return index
