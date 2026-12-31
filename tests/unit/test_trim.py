"""`metapool trim` with a stand-in for fastp: how the reads are read, what is asked of fastp, and that nothing it leaves out or does wrong
passes for a whole sample. The real one, on damaged files, full disks and stops: tests/runtime/check_trim.py."""
import contextlib
import gzip
import hashlib
import io
import json
from pathlib import Path
import random
import shlex
import struct
import subprocess
import tempfile
import time
import unittest
from unittest import mock
import zlib

import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)
from metapool import cli as metapool_cli
from metapool.cleaner.cli import pair_label
from metapool.gui import i18n
from metapool.gui.run_log import trimming_lines
from metapool.gui.samples import pair_by_common_name
from metapool.platform import unfinished
from metapool.results.krona_note import cleaning_totals
from metapool.runtime.helpers import Here
from metapool.trim import cli, reads, report, trim
from metapool.trim.provenance import find_trimming, samples_history
from metapool.trim.reads import TrimError
from metapool.trim.trim import KINDS, Sample, Settings

TRUSEQ = KINDS["truseq"]
PACKAGE = cli.fastp_package         # the function itself: most of these tests have a stand-in for it


def fastq(records, end="\n") -> bytes:
    return "".join(f"@{name}{end}{letters}{end}+{end}{quality}{end}" for name, letters, quality in records).encode()


def made(count: int, *, mate: int = 1, adapter: str = "", short: int = 5, seed: int = 1) -> list[tuple[str, str, str]]:
    """Reads of 100 letters; every `short`-th has only 40 (every second of those 20) letters before the adapter."""
    rng, found = random.Random(f"{seed}/{mate}"), []
    for number in range(count):
        whole = 100 if number % short else 40 if number % (2 * short) else 20
        letters = ("".join(rng.choices("ACGT", k=whole)) + adapter + "ACGT" * 30)[:100]
        found.append((f"R{number} {mate}:N:0", letters, "I" * 100))
    return found


class ReadsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "reads_R1.fq"

    def read(self, data: bytes, block: int = 1 << 20):
        self.path.write_bytes(data)
        with mock.patch.object(reads, "BLOCK", block):
            found = list(reads.records(self.path))
        for some in found:
            self.assertEqual(some.lengths, [len(one) for one in some.letters])
        return [(name.decode(), letters.decode(), quality.decode()) for some in found for name, letters, quality in zip(some.names, some.letters, some.qualities)]

    def test_the_same_reads_whatever_the_form(self):
        records = made(60)
        text, expected = fastq(records), [("@" + name, letters, quality) for name, letters, quality in records]

        def block(some: bytes) -> bytes:            # of BGZF
            body = (packer := zlib.compressobj(6, zlib.DEFLATED, -15)).compress(some) + packer.flush()
            return b"\x1f\x8b\x08\x04\0\0\0\0\0\xff\x06\0BC\x02\0" + struct.pack("<H", len(body) + 25) + body + struct.pack("<II", zlib.crc32(some), len(some))
        forms = {"text": text, "no last end": text[:-1],
                 "blank lines": text.replace(b"@R7 ", b"\n\n@R7 ") + b"\n\r\n", "an archive": gzip.compress(text), "several": b"".join(gzip.compress(text[at:at + 777]) for at in range(0, len(text), 777)),
                 "BGZF": b"".join(block(text[at:at + 1000]) for at in range(0, len(text), 1000)) + block(b""), "an empty archive before": gzip.compress(b"") + gzip.compress(text)}
        for form, data in forms.items():
            for size in (7, 256, 1 << 20):
                with self.subTest(form=form, block=size):
                    self.assertEqual(self.read(data, size), expected)

    def test_a_large_archive_is_unpacked_in_pieces(self):
        records = [(f"R{number}", "A" * 100, "I" * 100) for number in range(500)]
        with mock.patch.object(reads, "MOST", 64):
            self.assertEqual(len(self.read(gzip.compress(fastq(records)))), 500)

    def test_what_is_no_whole_file_of_reads_is_refused_with_its_place(self):
        records = made(9)
        lines = fastq(records).split(b"\n")[:-1]

        def changed(place, value):
            return b"\n".join([*lines[:place], *value, *lines[place + 1:]]) + b"\n"
        cases = {"in the middle of read 9": b"\n".join(lines[:-1]) + b"\n", "at read 3: it has 100 letters and 99": changed(11, [b"I" * 99]), "at read 9: it has 100 letters and 98": b"\n".join(lines)[:-2],
                 "at read 4: its third line": changed(14, [b"-"]), "at read 5: its line": changed(16, [b"R4"]), "at read 2: its line does not begin with @": changed(4, []),
                 "line ends of Windows (read 1)": fastq(records, "\r\n"), "Windows (read 7)": changed(24, [lines[24] + b"\r"]), "Windows (read 9)": b"\n".join(lines) + b"\r",
                 "Windows (read 5)": changed(18, [b"+\r" + b"I" * 100]), "at read 6: it has signs": changed(21, [b"ACGT\0" * 20]), "at read 8: it has signs": changed(31, [b"III " * 25]),
                 "at read 7: it has signs": changed(25, ["ACGé".encode() * 20]), "is not a FASTQ file": b"hello\n" * 9, "is FASTA": b">one\nACGT\n>two\nACGT\n", "in the middle of read 1": b"@one\nACGT"}
        for words, data in cases.items():
            for size in (11, 1 << 20):
                with self.subTest(words=words, block=size), self.assertRaises(TrimError) as caught:
                    self.read(data, size)
                self.assertIn(words, str(caught.exception))
                self.assertIn(self.path.name, str(caught.exception))

    def test_an_archive_that_is_cut_or_changed_is_refused(self):
        whole = gzip.compress(fastq(made(400)))
        turned = bytearray(whole)
        turned[len(whole) // 2] ^= 0x55
        for data in (whole[:-1], whole[:-9], whole[:len(whole) // 2], whole[:3], whole + b"more", whole[:-8] + bytes(8)):
            with self.subTest(length=len(data)), self.assertRaisesRegex(TrimError, "is damaged or cut short: its archive cannot be read further than read"):
                self.read(data, 100)
        with self.assertRaisesRegex(TrimError, "is damaged"):       # what it unpacks to is no reads before its sum tells
            self.read(bytes(turned), 100)

    def test_the_first_reads_are_asked_for_adapters_and_runs(self):
        records = made(50, adapter=TRUSEQ.first)
        records[1] = ("R1", "A" * 80 + "G" * 20, "#" * 100)
        records[2] = ("R2", "A" * 80 + "G" * 9 + "T" * 11, "K" * 100)
        records.append(("long", "ACGT" * 50, "5" * 200))
        self.path.write_bytes(fastq(records))
        found = reads.look(self.path, trim.marks())
        self.assertEqual((found["reads"], found["longest"], chr(found["lowest"]), chr(found["highest"]), found["poly_g"]), (51, 200, "#", "K", 1))
        self.assertEqual(found["marks"], [10, 10, 0, 0, 0, 0])       # R1's of TruSeq begins as R2's does
        with mock.patch.object(reads, "LOOK", 10), mock.patch.object(reads, "BLOCK", 512):
            self.assertEqual(reads.look(self.path)["reads"], 10)
        self.path.write_bytes(fastq([("once", TRUSEQ.first * 4, "I" * 4 * len(TRUSEQ.first)), ("never", "ACGT", "IIII")]))
        self.assertEqual(reads.look(self.path, trim.marks())["marks"][0], 1)            # reads are counted, not places
        self.path.write_bytes(b"\n")
        with self.assertRaisesRegex(TrimError, "holds no reads"):
            reads.look(self.path)

    def test_two_files_hold_the_same_reads_when_their_sums_are_the_same(self):
        first, second = self.path, self.path.with_name("reads_R2.fq")
        first.write_bytes(fastq([(f"R{number}/1", "ACGT", "IIII") for number in range(10)]))
        for spelled in ("R{}/2", "R{} 2:N:0", "R{}\tmore", "R{}"):
            second.write_bytes(gzip.compress(fastq([(spelled.format(number), "AC", "II") for number in range(10)])))
            with mock.patch.object(reads, "GROUP", 4):
                one, two = reads.tally(first), reads.tally(second)
            self.assertEqual((one["names"], one["records"], one["letters"], len(one["names"])), (two["names"], two["records"], 2 * two["letters"], 3))
            self.assertIsNone(reads.unlike(first, second))
        self.assertEqual((two["sha256"], two["size_bytes"]), (hashlib.sha256(second.read_bytes()).hexdigest(), second.stat().st_size))
        second.write_bytes(fastq([(f"R{number + (number == 7)}/2", "AC", "II") for number in range(10)]))
        self.assertNotEqual(reads.tally(first)["names"], reads.tally(second)["names"])
        self.assertEqual(reads.unlike(first, second), (8, "R7", "R8"))


class ChoiceTests(unittest.TestCase):
    def seen(self, marks=(0,) * 6, *, count=1000, runs=0, **more):
        return {"reads": count, "marks": list(marks), "poly_g": runs, "longest": 150, "lowest": 35, "highest": 74, **more}

    def test_the_adapters_are_those_the_first_reads_hold(self):
        cases = {(9, 0, 0, 0, 0, 0): "", (10, 0, 0, 0, 0, 0): "truseq", (3, 0, 0, 40, 0, 0): "", (3, 0, 40, 40, 0, 0): "nextera", (0, 0, 0, 0, 25, 0): "mgi"}
        for marks, kind in cases.items():
            with self.subTest(marks=marks):
                self.assertEqual(trim.decided(Settings(), [self.seen(marks)])["adapters"], kind)
        # of each file its own beginnings: what stands in R1 of R2's kind is no sign of it
        both = trim.decided(Settings(), [self.seen((0, 0, 0, 0, 6, 0)), self.seen((0, 0, 0, 0, 0, 5))])
        self.assertEqual((both["found"], both["adapters"], both["looked_at"]), ({"truseq": 0, "nextera": 0, "mgi": 11}, "mgi", 2000))
        self.assertEqual(trim.decided(Settings(adapters="nextera"), [self.seen((99, 0, 0, 0, 0, 0))])["adapters"], "nextera")

    def test_runs_of_g_are_cut_when_the_reads_have_them(self):
        for asked, runs, cut in (("auto", 0, False), ("auto", 1, False), ("auto", 2, True), ("yes", 0, True), ("no", 500, False)):
            with self.subTest(asked=asked, runs=runs):
                self.assertIs(trim.decided(Settings(poly_g=asked), [self.seen(count=10_000, runs=runs)])["poly_g"], cut)

    def test_what_fastp_is_told(self):
        def told(settings, kind, paired, runs=False):
            return " ".join(trim.arguments(settings, {"adapters": kind, "poly_g": runs}, paired))
        self.assertEqual(told(Settings(), "truseq", True, True),
                         f"--adapter_sequence {TRUSEQ.first} --adapter_sequence_r2 {TRUSEQ.second} --trim_poly_g --cut_tail --cut_tail_window_size 4 --cut_tail_mean_quality 20 "
                         "--qualified_quality_phred 15 --unqualified_percent_limit 40 --n_base_limit 5 --length_required 33 --dont_eval_duplication")
        self.assertNotIn("_r2", told(Settings(), "mgi", False))
        self.assertIn("--adapter_sequence ACGTACGT --adapter_sequence_r2 ACGTACGT ", told(Settings(), "ACGTACGT", True))
        self.assertIn("--adapter_sequence ACGTACGT --adapter_sequence_r2 TTTTTTTA ", told(Settings(), "ACGTACGT,TTTTTTTA", True))
        self.assertTrue(told(Settings(), "", False).startswith("--disable_adapter_trimming --disable_trim_poly_g"))      # else it guesses
        self.assertTrue(told(Settings(), "", True).startswith("--disable_trim_poly_g"))                                  # the overlap of pairs stays
        self.assertTrue(told(Settings(), "none", True).startswith("--disable_adapter_trimming"))
        self.assertNotIn("--cut_tail", told(Settings(tail_quality=0), "", True))

    def test_settings_that_mean_nothing_are_refused(self):
        for good in ({"adapters": "ACGTAC"}, {"adapters": "ACGTAC,GGGGGG"}, {"tail_quality": 0}, {"tail_quality": 30}, {"shortest": 1}, {"shortest": 1000}):
            Settings(**good)
        for wrong in ({"adapters": "ACGTA"}, {"adapters": "acgtac"}, {"adapters": "ACGTAN"}, {"adapters": "ACGTAC,"}, {"adapters": "ACGTAC,ACGTAC,ACGTAC"}, {"adapters": ""}, {"tail_quality": 31},
                      {"tail_quality": -1}, {"shortest": 0}, {"shortest": 1001}, {"poly_g": "maybe"}):
            with self.subTest(wrong=wrong), self.assertRaises(TrimError):
                Settings(**wrong)

    def test_reads_of_other_sequencers_are_refused(self):
        sample = Sample("S", "S", Path("a.fq"), Path("b.fq"))
        trim.checked(sample, [self.seen(), self.seen(lowest=59, highest=75)])        # good reads whose worst quality is 26
        for words, wrong in (("a letters", {"longest": 1001}), ("Phred", {"lowest": 66, "highest": 104})):
            with self.subTest(words=words), self.assertRaises(TrimError) as caught:
                trim.checked(sample, [self.seen(), self.seen(**wrong)])
            self.assertIn("b.fq", str(caught.exception))

    def test_the_adapters_are_named_for_people(self):
        said = [trim.adapters_named(kind, paired, str) for kind, paired in (("truseq", True), ("none", True), ("", True), ("", False), ("ACGTAC", True))]
        self.assertEqual(said, ["Illumina TruSeq", "not cut", "by the overlap of pairs", "none known found", "ACGTAC"])


class Fastp:
    """Stands for fastp and for what runs it: cuts the adapter off and leaves out what is too short, or does one of its slips."""
    last_elapsed_seconds, last_peak_rss_mb = 12.34, 151.7

    def __init__(self):
        self.stops_at, self.said, self.record, self.turned, self.passed, self.calls, self.stopped, self.ends_after = None, "", None, False, 0, [], 0, 0

    def __call__(self, *_, **__):       # in place of ProcessRunner(cancel_event=…)
        return self

    def stop_running(self):
        self.stopped += 1

    def run(self, argv, *, cwd, stdout, stderr):
        told = dict(zip(argv, argv[1:]))
        self.calls.append(argv)
        until = time.monotonic() + 20
        while self.stopped < self.ends_after and time.monotonic() < until:
            time.sleep(0.01)
        Path(stderr).write_bytes(b"Read1 before filtering:\n\xff\n" + self.said.encode())
        if self.said:
            raise subprocess.CalledProcessError(255, argv)
        files = [self.files[Path(told[option]).name] for option in ("--in1", "--in2") if option in told]
        mates = [[(name.decode(), letters.decode(), quality.decode()) for some in reads.records(path) for name, letters, quality in zip(some.names, some.letters, some.qualities)] for path in files]
        pairs = list(zip(*mates))[:self.stops_at]
        kept, cut = [], 0
        for pair in pairs:
            new = []
            for (name, letters, quality), option in zip(pair, ("--adapter_sequence", "--adapter_sequence_r2")):
                end = letters.find(told.get(option, "none")[:12])
                end = len(letters) if end < 0 else end
                cut += len(letters) - end
                new.append((name[1:], letters[:end], quality[:end]))
            if all(len(one[1]) >= int(told["--length_required"]) for one in new):
                kept.append(new)
        sides = [list(side) for side in zip(*kept)] or [[] for _ in files]
        if self.turned:
            sides[-1].reverse()
        for option, side in zip(("--out1", "--out2"), sides):
            (Path(cwd) / told[option]).write_bytes(gzip.compress(fastq(side)) if side else b"")

        def numbers(sides):
            letters = sum(len(one[1]) for side in sides for one in side)
            return {"total_reads": sum(map(len, sides)), "total_bases": letters, "q30_bases": letters}
        whole = {"before": [[(name, letters, quality) for name, letters, quality in side] for side in zip(*pairs)], "after": sides}
        found = {"summary": {f"{when}_filtering": numbers(some) for when, some in whole.items()}, "adapter_cutting": {"adapter_trimmed_reads": 7, "adapter_trimmed_bases": cut},
                 "filtering_result": {"passed_filter_reads": len(kept) * len(files) + self.passed, "low_quality_reads": 0, "too_many_N_reads": 0, "too_short_reads": (len(pairs) - len(kept)) * len(files), "too_long_reads": 0},
                 **{f"read{mate}_{when}_filtering": {**numbers([side]), "quality_curves": {"mean": [30.0, 36.5, 20.25]}} for when, some in whole.items() for mate, side in enumerate(some, 1)}}
        (Path(cwd) / told["--json"]).write_text(json.dumps(found) if self.record is None else self.record, encoding="utf-8")


class WithFastp(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.runner, links = Fastp(), {}
        self.runner.files = links
        # an ordinary account of Windows may not make links: the stand-in is told where they lead
        linked = mock.patch.object(Path, "symlink_to", lambda link, target: links.__setitem__(link.name, target))
        linked.start()
        self.addCleanup(linked.stop)

    def sample(self, label="S1", *texts: bytes, suffix=".fastq") -> Sample:
        texts = texts or (fastq(made(100, adapter=TRUSEQ.first)), fastq(made(100, mate=2, adapter=TRUSEQ.second)))
        files = [self.folder / f"{label}_R{mate}{suffix}" for mate in range(1, len(texts) + 1)]
        for path, text in zip(files, texts):
            path.write_bytes(text)
        return Sample(label, label, files[0], files[1] if len(files) > 1 else None)


class SampleTests(WithFastp):
    def trimmed(self, sample, settings=Settings(), look=1000) -> dict:
        (out := self.folder / "new").mkdir(exist_ok=True)
        with mock.patch.object(reads, "LOOK", look), mock.patch.object(reads, "BLOCK", 2000):
            seen = [reads.look(path, trim.marks()) for path in sample.files]
        return trim.trim_sample(self.runner, Path("fastp"), Here(reads.work), sample, seen, out, settings, 1)

    def test_every_read_is_accounted_for(self):
        for packed in (False, True):
            texts = [fastq(made(100, mate=mate, adapter=letters)) for mate, letters in ((1, TRUSEQ.first), (2, TRUSEQ.second))]
            sample = self.sample("S1", *(gzip.compress(text) if packed else text for text in texts), suffix=".reads")     # its name does not say what it is
            entry = self.trimmed(sample)
            with self.subTest(packed=packed):
                self.assertEqual((entry["records"], entry["kept"], {why: left for why, left in entry["left_out"].items() if left}), (100, 90, {"too_short": 10}))
                self.assertEqual((entry["letters_before"], entry["letters_after"], entry["adapters"], entry["poly_g"], entry["found"]["truseq"]), (20_000, 2 * (80 * 100 + 10 * 40), "truseq", False, 40))
                self.assertEqual([one["sha256"] for one in entry["inputs"]], [hashlib.sha256(path.read_bytes()).hexdigest() for path in sample.files])
                self.assertEqual([one["sha256"] for one in entry["outputs"]], [hashlib.sha256((self.folder / "new" / one["file"]).read_bytes()).hexdigest() for one in entry["outputs"]])
                self.assertEqual(entry["links"], {f"in_S1_R{mate}.fastq{'.gz' if packed else ''}": str(path.resolve()) for mate, path in zip((1, 2), sample.files)})
                command = shlex.split(entry["command"])
                self.assertEqual(command[:9], ["fastp", "--in1", list(entry["links"])[0], "--in2", list(entry["links"])[1], "--out1", "S1_R1.trimmed.fq.gz", "--out2", "S1_R2.trimmed.fq.gz"])
                self.assertEqual(command[command.index("--thread") + 1], "2")            # on one it does not notice a full disk
                self.assertEqual((entry["seconds"], entry["peak_mb"], entry["cleaning"]), (12.3, 152, None))
        single = self.sample("one", fastq(made(20)))
        entry = self.trimmed(single)
        self.assertEqual(([one["file"] for one in entry["outputs"]], entry["adapters"], "--disable_adapter_trimming" in entry["command"], "--in2" in entry["command"]), (["one.trimmed.fq.gz"], "", True, False))

    def test_a_sample_of_which_nothing_is_left_is_an_empty_archive(self):
        entry = self.trimmed(self.sample(), Settings(shortest=101))
        self.assertEqual((entry["kept"], entry["left_out"]["too_short"], entry["letters_after"], entry["q30_after"]), (0, 100, 0, 0.0))
        self.assertEqual([gzip.decompress((self.folder / "new" / one["file"]).read_bytes()) for one in entry["outputs"]], [b"", b""])

    def refused(self, sample, words):
        with self.assertRaises(TrimError) as caught:
            self.trimmed(sample, look=10)           # what is wrong stands behind the reads that are looked at first
        self.assertIn(words, str(caught.exception))

    def test_what_fastp_leaves_unsaid_is_found(self):
        self.runner.stops_at = 50           # it took the rest for the end of the file, and ended well
        self.refused(self.sample(), "the numbers of fastp are not those of the files: 50/100, 5000/10000, 50/100, 5000/10000, 50/50")
        self.runner.stops_at, self.runner.passed = None, -2
        self.refused(self.sample(), "198/200")
        self.runner.passed, self.runner.turned = 0, True
        self.refused(self.sample(), "the two new files do not hold the same reads in the same order")
        self.runner.turned, self.runner.record = False, '{"summary": '
        self.refused(self.sample(), "the disk of the new folder is full")
        self.runner.record, self.runner.said = None, "ERROR: pwrite failed: No space left on device\n"
        self.refused(self.sample(), "the disk of the new folder is full")
        self.runner.said = "ERROR: something else\n"
        self.refused(self.sample(), "fastp has failed: ERROR: something else")

    def test_files_that_are_not_whole_or_not_mates_are_named(self):
        one, two = fastq(made(100)), fastq(made(100, mate=2))
        lines = two.splitlines(keepends=True)
        self.runner.ends_after = 2          # the first stop came before there was a program to stop
        self.refused(self.sample("cut", one[:-70], two), "cut_R1.fastq is damaged at read 100")
        self.assertEqual(self.runner.stopped, 2)
        self.runner.ends_after = 0
        self.refused(self.sample("fewer", one, b"".join(lines[:360])), "fewer: its two files hold different numbers of reads, 100 and 90")
        self.refused(self.sample("shifted", one, b"".join(lines[4:] + lines[:4])), "differ at pair 1: R0 and R1")


class CommandTests(WithFastp):
    def setUp(self):
        super().setUp()
        cli.STOP.clear()
        self.addCleanup(cli.STOP.clear)
        self.claims, self.out = self.folder / "claims", self.folder / "made here" / "trimmed"
        for owner, name, value in ((cli, "linux_path", Path), (metapool_cli, "linux_path", Path), (cli, "claims_folder", lambda _: self.claims), (cli, "ProcessRunner", self.runner), (cli.sys, "platform", "linux"),
                                   (cli, "fastp_package", lambda: (Path("fastp"), {"build_id": "fastp-1.4.0", "version": "1.4.0", "tools_json_sha256": "0" * 64}))):
            patched = mock.patch.object(owner, name, value)
            patched.start()
            self.addCleanup(patched.stop)
        from metapool.runtime import helpers
        here = mock.patch.object(helpers, "start", lambda count, setup, work, **how: Here(work, how["check"]))
        here.start()
        self.addCleanup(here.stop)

    def run_it(self, samples: list[Sample], *arguments, json_progress=True):
        table = self.folder / "samples.tsv"
        table.write_text("".join("\t".join([one.label, *map(str, one.files)]) + "\n" for one in samples), encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--samples", str(table), "--out", str(self.out), "--threads", "4", *(["--json-progress"] if json_progress else []), *map(str, arguments)])
        self.events = [json.loads(line) for line in out.getvalue().splitlines()] if json_progress else []
        self.said, self.err = out.getvalue(), err.getvalue()
        return code

    def left(self):
        return [path.name for path in self.out.parent.iterdir() if path != self.out] + [path.name for path in self.claims.glob("*") if path.name != "claims.lock"]

    def test_reads_that_were_cleaned_before_get_an_advice(self):
        sample = self.sample("Bee")
        cleaned = Sample("Bee", "", *(path.rename(path.with_name(f"Bee_R{mate}.clean.fq.gz")) for mate, path in enumerate(sample.files, 1)))
        self.assertEqual(self.run_it([cleaned], json_progress=False), 0, self.err)
        self.assertNotIn("MetaCleaner", self.said)
        (cleaned.first.parent / "cleaning.json").write_text("{}", encoding="utf-8")
        self.out = self.out.with_name("again")
        self.assertEqual(self.run_it([cleaned], json_progress=False), 0, self.err)
        self.assertIn("Samples that MetaCleaner has cleaned already: 1. It knows a read of the host by its whole length", self.said)

    def test_each_sample_appears_whole_with_its_record_and_the_page(self):
        samples = [self.sample("Bee <7>".replace("<", "_").replace(">", "_")), self.sample("bee _7_ ")]
        samples = [Sample("Bee <7>", "", *samples[0].files), Sample("bee «7»", "", *samples[1].files)]
        self.assertEqual(self.run_it(samples, "--shortest", 30), 0, self.err)
        record = json.loads((self.out / "trimming.json").read_text(encoding="utf-8"))
        names = [one["file"] for entry in record["samples"] for one in entry["outputs"]] + [entry["fastp_json"] for entry in record["samples"]]
        self.assertEqual({path.name for path in self.out.iterdir()}, {*names, "trimming.json", "trimming.html"})
        self.assertEqual(len({name.casefold() for name in names}), 6)
        self.assertEqual((record["kind"], record["asked"], record["settings"]), ("trimming", 2, {"adapters": "auto", "tail_quality": 20, "shortest": 30, "poly_g": "auto"}))
        self.assertEqual([(entry["label"], entry["kept"]) for entry in record["samples"]], [("Bee <7>", 90), ("bee «7»", 90)])
        page = (self.out / "trimming.html").read_text(encoding="utf-8")
        for words in ("Bee &lt;7&gt;", "Illumina TruSeq", "90.0%", "Too short", "<polyline class=now", "fastp 1.0. iMeta"):
            self.assertIn(words, page)
        self.assertEqual([page.count(words) for words in ("<summary>bee «7»</summary>", "<polyline class=was", "<polyline class=now")], [1, 4, 4])     # the last sample too
        self.assertNotIn("Too many N", page)        # a column nothing stands in
        self.assertNotIn("Runs of G", page)
        for entry in record["samples"][:1]:
            entry["poly_g"] = True
        self.assertRegex(report.page(record, [[], []]), "(?s)Runs of G.*<td>cut</td>.*<td>not cut</td>")
        self.assertNotIn("http", page)
        self.assertEqual([event["event"] for event in self.events], ["sample", "sample_done"] * 2 + ["done"])
        self.assertEqual((self.events[1]["records"], self.events[1]["kept"], self.events[1]["adapters"], self.events[-1]["left_out"], self.events[-1]["folder"]), (100, 90, "truseq", 20, str(self.out)))
        self.assertEqual(self.left(), [])
        for language in ("ru", "ja"):
            self.assertIn(f"<html lang={language}>", report.page(record, [[], []], language))
        self.assertEqual(self.run_it(samples), 2)
        self.assertIn("is there already: give a new folder", self.events[-1]["message"])

    def test_the_samples_done_before_a_damaged_one_stay(self):
        good, bad = self.sample("good"), self.sample("bad", fastq(made(100))[:-50], fastq(made(100, mate=2)))
        with mock.patch.object(reads, "LOOK", 10), mock.patch.object(reads, "BLOCK", 2000):         # found when it is read whole, after the good one
            self.assertEqual(self.run_it([good, bad]), 1)           # 2: refused before the work
        self.assertEqual((self.events[-1]["event"], self.events[-1]["done"], self.events[-1]["asked"], self.events[-1]["folder"]), ("refused", 1, 2, str(self.out)))
        self.assertIn("bad_R1.fastq is damaged at read 100", self.events[-1]["message"])
        self.assertNotIn("Done before that", self.events[-1]["message"])         # the window says it with its own name of the folder
        self.assertIn(f"Done before that: 1 of 2 samples, in {self.out}", self.err)
        record = json.loads((self.out / "trimming.json").read_text(encoding="utf-8"))
        self.assertEqual([entry["label"] for entry in record["samples"]], ["good"])
        self.assertEqual({path.name for path in self.out.iterdir()}, {"good_R1.trimmed.fq.gz", "good_R2.trimmed.fq.gz", "good.fastp.json", "trimming.json", "trimming.html"})
        self.assertEqual(self.left(), [])

    def test_a_record_the_disk_does_not_take_publishes_nothing(self):
        written = cli.written

        def full(path, text):
            if path.name == cli.RECORD and '"label": "second"' in text:
                raise OSError(28, "No space left on device")
            written(path, text)
        with mock.patch.object(cli, "written", full):
            self.assertEqual(self.run_it([self.sample("first"), self.sample("second")]), 1)
        self.assertIn("No space left on device", self.events[-1]["message"])
        self.assertEqual((self.events[-1]["done"], len(list(self.out.iterdir()))), (1, 5))
        self.assertEqual(self.left(), [])

    def test_a_stop_keeps_the_samples_that_are_done(self):
        real = cli.trim_sample

        def second_is_stopped(*arguments):
            entry = real(*arguments)
            if arguments[3].label == "second":
                cli.STOP.set()
            return entry
        with mock.patch.object(cli, "trim_sample", second_is_stopped):
            self.assertEqual(self.run_it([self.sample("first"), self.sample("second"), self.sample("third")]), 2)
        self.assertEqual((self.events[-1]["message"], self.events[-1]["done"]), ("Stopped as requested; nothing unfinished was published", 1))
        self.assertEqual(len(list(self.out.iterdir())), 5)
        self.assertEqual(self.left(), [])

    def test_what_cannot_be_done_is_said_before_the_work(self):
        sample = self.sample()
        with mock.patch.object(cli.shutil, "disk_usage", return_value=mock.Mock(free=5_000)):
            self.assertEqual(self.run_it([sample]), 2)
        self.assertIn("The new files need about 0.0 GiB, and the disk of the new folder has 0.0 GiB free", self.events[-1]["message"])
        self.assertEqual(self.run_it([sample], "--adapters", "ACGTN"), 2)
        self.assertEqual(self.run_it([sample, self.sample("text", b"hello\n" * 40, b"hello\n" * 40)]), 2)
        self.assertIn("text_R1.fastq is not a FASTQ file", self.events[-1]["message"])
        self.assertEqual(self.runner.calls, [])         # not one was begun
        self.assertFalse(self.out.exists())
        self.assertEqual(self.run_it([sample], json_progress=False), 0)
        self.assertIn("[1/1] S1: 100 pairs, kept 90\n", self.said)
        with mock.patch.object(cli.sys, "platform", "win32"):
            self.assertEqual(self.run_it([sample]), 2)

    def test_the_package_is_asked_for(self):
        with self.assertRaisesRegex(TrimError, "The package of fastp is not installed: .*none"):
            PACKAGE(self.folder / "none")


class HistoryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def pinned(self, *names):
        found = []
        for name in names:
            (self.folder / name).write_bytes(name.encode())
            found.append({"file": name, "sha256": hashlib.sha256(name.encode()).hexdigest(), "size_bytes": len(name)})
        return found

    def trimming(self, *names, **more):
        entry = {"label": "S", "paired": len(names) == 2, "records": 100, "kept": 90, "adapters": "truseq", "outputs": self.pinned(*names), "cleaning": None, **more}
        (self.folder / "trimming.json").write_text(json.dumps({"kind": "trimming", "version": "1.1", "fastp": {"version": "1.4.0"}, "settings": {"shortest": 33}, "samples": [entry]}), encoding="utf-8")
        return [self.folder / name for name in names]

    def cleaning(self, *names, **more):
        entry = {"label": "S", "paired": len(names) == 2, "records": 100, "removed": 60, "kept": 40, "outputs": self.pinned(*names), **more}
        (self.folder / "cleaning.json").write_text(json.dumps({"program": "MetaCleaner", "version": "1.1", "host": {"id": "bee", "organism": "Apis mellifera", "accession": "GCF", "kept": "all"}, "samples": [entry]}), encoding="utf-8")
        return [self.folder / name for name in names]

    def test_only_the_files_of_the_record_are_known(self):
        first, second = self.trimming("a_R1.trimmed.fq.gz", "a_R2.trimmed.fq.gz")
        found = find_trimming(first, second)
        self.assertEqual((found["records_before"], found["kept"], found["adapters"], found["fastp_version"], found["paired"]), (100, 90, "truseq", "1.4.0", True))
        self.assertIsNone(find_trimming(second, first))
        self.assertIsNone(find_trimming(first))
        first.write_bytes(first.read_bytes()[::-1])         # as long as it was
        self.assertIsNone(find_trimming(first, second))
        for damaged in ("", "[]", '{"kind": "trimming"}', '{"kind": "other", "samples": []}', '{"kind": "trimming", "samples": [1]}'):
            (self.folder / "trimming.json").write_text(damaged, encoding="utf-8")
            self.assertIsNone(find_trimming(first, second), damaged)
        self.trimming("a_R1.trimmed.fq.gz", "a_R2.trimmed.fq.gz", kept=101)
        self.assertIsNone(find_trimming(first, second))

    def test_reads_that_were_cleaned_then_trimmed_and_the_other_way_round(self):
        before = {"label": "S", "paired": False, "host": {}, "records_before": 500, "removed": 400, "kept": 100}
        path, = self.trimming("a.trimmed.fq.gz", cleaning=before)
        found = samples_history([{"r1": str(path), "r2": None}])
        self.assertEqual((found["cleaning"][0]["records_before"], found["cleaning"][0]["kept_after_trimming"], found["trimming"][0]["records_before"]), (500, 90, 100))
        self.assertEqual(cleaning_totals(found["cleaning"], None), {"before": 500, "removed": 400, "kept": 90, "trimmed": 10, "paired": False})
        done = {"label": "S", "paired": False, "records_before": 200, "kept": 100, "adapters": ""}
        path, = self.cleaning("b.clean.fq.gz", trimming=done)
        found = samples_history([{"r1": str(path), "r2": None}, {"r1": str(self.folder / "none.fq")}])
        self.assertEqual((found["cleaning"][0]["records_before"], found["cleaning"][1], found["trimming"]), (100, None, [done, None]))
        self.assertEqual(cleaning_totals(found["cleaning"], 1), {"before": 100, "removed": 60, "kept": 40, "trimmed": 0, "paired": False})
        self.assertEqual(samples_history([{"r1": str(self.folder / "none.fq")}]), {"cleaning": None, "trimming": None})

    def test_the_log_of_an_analysis_says_it(self):
        self.addCleanup(i18n.set_language, i18n.language())
        i18n.set_language("en")
        samples = [{"number": 1, "label": "A"}, {"number": 2, "label": "B"}]
        lines = trimming_lines([{"records_before": 2000, "kept": 1990, "adapters": "nextera", "paired": True}, None], samples)
        self.assertEqual(lines[1:], ["Trimming of the reads (fastp):", "  01  A: before trimming 2,000, left out 10 (0.50%), kept 1,990; adapters: Illumina Nextera", "  02  B: not trimmed by MetaPool"])
        self.assertEqual(trimming_lines(None, samples), [])

    def test_the_new_files_are_known_as_mates(self):
        files = [Path(name) for name in ("S1_R1.trimmed.fq.gz", "S1_R2.trimmed.fq.gz", "S2_R1.clean.fq.gz", "S2_R2.clean.fq.gz")]
        self.assertEqual(pair_by_common_name(files)[::2], ([tuple(files[:2]), tuple(files[2:])], ["S1", "S2"]))
        for first, name in (("S1_R1.trimmed.fq.gz", "S1"), ("S1_R1.clean.fq.gz", "S1"), ("S1_S7_L001_R1_001.fastq.gz", "S1_S7_L001"), ("S1_1.fq", "S1"), ("S1R1.fq", "S1"), ("lane.R1.fastq", "lane"),
                            ("S1_R1.host.fq.gz", "S1.host"), ("one.fq", "itself")):
            with self.subTest(first=first):
                self.assertEqual(pair_label("itself", Path("a") / first, Path("b") / first.replace("R1", "R2").replace("_1.", "_2.")), name)

    def test_what_a_killed_one_left_is_known_by_its_name(self):
        self.assertTrue(unfinished.NAME.match(".trimmed_20261231-120000.trimming-0123456789ab"))


if __name__ == "__main__":
    unittest.main()
