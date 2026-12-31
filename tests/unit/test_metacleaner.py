"""MetaCleaner core with a fake aligner: Bowtie2 itself is checked in
WSL by tests/runtime/check_metacleaner.py."""
import contextlib
import gzip
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)
from metapool.cleaner import clean, host
from metapool.cleaner.reads import raw_records

# Reads tab5 from stdin; a read is «host» if its sequence starts with GGGG.
FAKE = textwrap.dedent("""
    import sys
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    lines = [line.rstrip("\\n").split("\\t") for line in sys.stdin]
    if mode == "fail":
        sys.exit(3)
    if mode == "swap" and len(lines) > 1:
        lines[0], lines[1] = lines[1], lines[0]
    if mode == "short":
        lines = lines[:-1]
    out = sys.stdout
    out.write("@HD\\tVN:1.0\\n")
    for name, seq, qual in lines:
        flag = 0 if seq.startswith("GGGG") else 4
        out.write(f"{name}\\t{flag}\\t*\\t0\\t0\\t*\\t*\\t0\\t0\\t{seq}\\t{qual}\\n")
""")


# Reads long enough to be judged (clean.MIN_LETTERS): H is «host» for the fake aligner.
H, M, T, C = "GGGG" + "ACGT" * 8, "ACGT" * 9, "TTAC" * 9, "CCAG" * 9
Q = "F" * 36


class CleanerTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)
        self.fake = self.root / "fake_aligner.py"
        self.fake.write_text(FAKE, encoding="utf-8", newline="")

    def tearDown(self):
        self.folder.cleanup()

    def argv(self, mode=""):
        return [sys.executable, "-I", str(self.fake), *([mode] if mode else [])]

    def run_clean(self, first, second=None, mode="", host_out=False):
        out1 = self.root / "c1.fq.gz"
        out2 = self.root / "c2.fq.gz" if second is not None else None
        h1 = self.root / "h1.fq.gz" if host_out else None
        h2 = self.root / "h2.fq.gz" if host_out and second is not None else None
        counts = clean.clean_sample(self.argv(mode), first, second, out1, out2, host_first=h1, host_second=h2,
                                    stderr_path=self.root / "err.txt")
        return counts, out1, out2, h1

    def test_single_reads_keep_exact_bytes_skip_blank_lines_and_read_gzip_by_content(self):
        text = (f"@m1 comment\n{M}\n+\n{Q}\n\n"
                f"@h1\n{H}\n+\n{Q}\n"
                f"@m2\r\n{T}\r\n+m2\r\n{Q}\r\n"
                "@e1\n\n+\n\n")
        source = self.root / "reads.fastq"  # gzip content behind a plain name
        with gzip.open(source, "wb") as stream:
            stream.write(text.encode())
        counts, out1, _, _ = self.run_clean(source)
        self.assertEqual((counts["records"], counts["removed"], counts["kept"]), (4, 1, 3))
        self.assertEqual(gzip.open(out1, "rb").read(),
                         f"@m1 comment\n{M}\n+\n{Q}\n@m2\r\n{T}\r\n+m2\r\n{Q}\r\n@e1\n\n+\n\n".encode())

    def test_a_read_too_short_to_judge_is_never_removed_on_its_own(self):
        # bee check 01: a 2-letter read «aligned»; under 30 letters a read is no host evidence
        source = self.root / "reads.fq"
        short_host = H[:clean.MIN_LETTERS - 1]
        source.write_text(f"@s1\n{short_host}\n+\n{'F' * len(short_host)}\n@h1\n{H}\n+\n{Q}\n", encoding="utf-8",
                          newline="")
        counts, out1, _, _ = self.run_clean(source)
        self.assertEqual((counts["removed"], counts["kept"], counts["too_short_to_judge"]), (1, 1, 1))
        self.assertIn("never removed on its own", counts["short_read_rule"])
        r1, r2 = self.root / "r1.fq", self.root / "r2.fq"
        r1.write_text(f"@p1/1\n{short_host}\n+\n{'F' * len(short_host)}\n", encoding="utf-8", newline="")
        r2.write_text(f"@p1/2\n{H}\n+\n{Q}\n", encoding="utf-8", newline="")
        (self.root / "c1.fq.gz").unlink()
        counts, _, _, _ = self.run_clean(r1, r2)
        self.assertEqual(counts["removed"], 1)  # its mate aligned: the pair goes

    def test_fasta_multiline_records_stay_whole(self):
        source = self.root / "reads.fa"
        source.write_text(f">m1\n{M[:20]}\n{M[20:]}\n>h1 x\n{H}\n>m2\n{T}", encoding="utf-8", newline="")
        counts, out1, _, _ = self.run_clean(source)
        self.assertEqual(counts["kept"], 2)
        self.assertEqual(gzip.open(out1, "rb").read(), f">m1\n{M[:20]}\n{M[20:]}\n>m2\n{T}\n".encode())

    def test_a_pair_goes_if_either_mate_is_host(self):
        r1, r2 = self.root / "r1.fq", self.root / "r2.fq"
        mates = [("p1", M, M), ("p2", H, M), ("p3", M, H), ("p4", H, H), ("p5", T, C)]
        r1.write_text("".join(f"@{n}/1\n{a}\n+\n{'F' * len(a)}\n" for n, a, _ in mates), encoding="utf-8", newline="")
        r2.write_text("".join(f"@{n}/2\n{b}\n+\n{'F' * len(b)}\n" for n, _, b in mates), encoding="utf-8", newline="")
        counts, out1, out2, h1 = self.run_clean(r1, r2, host_out=True)
        self.assertEqual((counts["records"], counts["removed"], counts["kept"]), (5, 3, 2))
        names = lambda path: [r.raw.split(b"\n")[0].decode() for r in raw_records(path)]  # noqa: E731
        self.assertEqual(names(out1), ["@p1/1", "@p5/1"])
        self.assertEqual(names(out2), ["@p1/2", "@p5/2"])
        self.assertEqual(names(h1), ["@p2/1", "@p3/1", "@p4/1"])
        self.assertIn("either mate", counts["pair_rule"])

    def test_any_mismatch_stops_and_leaves_no_output(self):
        source = self.root / "reads.fq"
        source.write_text(f"@a\n{M}\n+\n{Q}\n@b\n{H}\n+\n{Q}\n@c\n{T}\n+\n{Q}\n", encoding="utf-8", newline="")
        for mode, message in (("fail", "exit code 3"), ("swap", "out of input order"), ("short", "stopped after")):
            with self.subTest(mode=mode):
                with self.assertRaisesRegex(clean.CleaningError, message):
                    self.run_clean(source, mode=mode)
                self.assertFalse((self.root / "c1.fq.gz").exists())

    def test_unequal_mate_files_are_refused(self):
        r1, r2 = self.root / "r1.fq", self.root / "r2.fq"
        r1.write_text("@a/1\nACGT\n+\nFFFF\n@b/1\nACGT\n+\nFFFF\n", encoding="utf-8", newline="")
        r2.write_text("@a/2\nACGT\n+\nFFFF\n", encoding="utf-8", newline="")
        with self.assertRaisesRegex(clean.CleaningError, "fewer reads"):
            self.run_clean(r1, r2)
        self.assertFalse((self.root / "c2.fq.gz").exists())

    def test_mates_in_another_order_are_refused(self):
        """Mates go together by their place in the files, here and in Bowtie2: ordered otherwise, the host of one
        read would take another read away without a word."""
        r1, r2 = self.root / "r1.fq", self.root / "r2.fq"
        r1.write_text(f"@a/1\n{H}\n+\n{'F' * len(H)}\n@b/1\n{M}\n+\n{'F' * len(M)}\n", encoding="utf-8", newline="")
        r2.write_text(f"@b/2\n{M}\n+\n{'F' * len(M)}\n@a/2\n{H}\n+\n{'F' * len(H)}\n", encoding="utf-8", newline="")
        with self.assertRaisesRegex(clean.CleaningError, r"R1/R2 names differ at pair 1: 'a' and 'b'"):
            self.run_clean(r1, r2)
        self.assertFalse((self.root / "c1.fq.gz").exists())
        r2.write_text(f"@a 1:N:0\n{H}\n+\n{'F' * len(H)}\n@b\n{M}\n+\n{'F' * len(M)}\n", encoding="utf-8", newline="")
        counts = self.run_clean(r1, r2)[0]      # a name ends at its first space, tab or /
        self.assertEqual((counts["records"], counts["removed"], counts["kept"]), (2, 1, 1))

    def test_bowtie2_settings(self):
        argv = clean.bowtie2_argv("bt2", "idx/host", 4, True)
        for option in ("--end-to-end", "--sensitive", "--reorder", "--tab5"):
            self.assertIn(option, argv)
        self.assertEqual(argv[argv.index("-k") + 1], "1")
        self.assertNotIn("-S", argv)  # "-S -" writes a file named "-"
        self.assertNotIn("--un-conc", argv)


class HostTests(unittest.TestCase):
    def test_headers_are_classed(self):
        cases = {"NC_037638.1 Apis mellifera strain DH4 linkage group LG1, Amel_HAv3.1, whole genome shotgun sequence":
                 "chromosome",
                 "NC_001566.1 Apis mellifera ligustica mitochondrion, complete genome": "mitochondrion",
                 "NW_020555788.1 Apis mellifera strain DH4 unplaced genomic scaffold Group1.1": "unplaced",
                 "CM012345.1 Salmo salar chromosome ssa01": "chromosome",
                 "chr3": "chromosome", "chrM": "mitochondrion", "chrUn_KI270302v1": "unplaced",
                 "contig_17": "unplaced", "seq42": "other"}
        for header, kind in cases.items():
            self.assertEqual(host.classify(header), kind, header)

    def test_selection_keeps_chromosomes_and_mt_and_warns(self):
        with tempfile.TemporaryDirectory() as folder:
            fasta = Path(folder) / "g.fna"
            fasta.write_text(">NC_1.1 X chromosome 1\nACGT\nAC\n>NW_2.1 X unplaced scaffold\nGG\n", encoding="utf-8", newline="")
            summary = host.summarize(fasta)
            keep, warnings = host.selection(summary, keep_unplaced=False)
            self.assertEqual(keep, {"NC_1.1"})
            self.assertEqual(summary["kinds"]["chromosome"], {"sequences": 1, "letters": 6})
            self.assertTrue(any("mitochondrion" in warning for warning in warnings))
            self.assertEqual(host.selection(summary, keep_unplaced=True)[0], {"NC_1.1", "NW_2.1"})
            selected = Path(folder) / "selected.fna"
            counts = host.write_selected(fasta, keep, [], selected)
            self.assertEqual(selected.read_text(), ">NC_1.1 X chromosome 1\nACGT\nAC\n")
            self.assertEqual(counts, {"sequences": 1, "letters": 6})

    def test_a_genome_without_chromosome_names_is_kept_whole(self):
        with tempfile.TemporaryDirectory() as folder:
            fasta = Path(folder) / "g.fa"
            fasta.write_text(">seq1\nACGT\n>seq2 mitochondrion\nGG\n", encoding="utf-8", newline="")
            keep, warnings = host.selection(host.summarize(fasta), keep_unplaced=False)
            self.assertEqual(keep, {"seq1", "seq2"})
            self.assertTrue(any("every sequence is kept" in warning for warning in warnings))

    def test_build_refuses_short_memory_and_a_bad_id(self):
        with tempfile.TemporaryDirectory() as folder:
            fasta = Path(folder) / "g.fa"
            fasta.write_text(">chr1\n" + "ACGT" * 10 + "\n>chrM\nAC\n", encoding="utf-8", newline="")
            with self.assertRaises(ValueError):
                host.build_host(fasta, Path(folder) / "hosts", "bad id", organism="x", accession="y",
                                bowtie2_build=["false"], bowtie2_package={})
            with self.assertRaisesRegex(MemoryError, "needs about"):
                host.build_host(fasta, Path(folder) / "hosts", "x1", organism="x", accession="y",
                                bowtie2_build=["false"], bowtie2_package={}, available_mb=100)
            self.assertFalse((Path(folder) / "hosts").exists())


class OutputNameTests(unittest.TestCase):
    """Labels of a --samples table go into file names safely."""

    def test_a_name_is_cut_where_bowtie2_cuts_it(self):
        # a no-break space (or \x1c) ends a name for str.split and not for bytes.split: the summary named the
        # sequence otherwise than the writer, and it was left out of the index without a word
        with tempfile.TemporaryDirectory() as folder:
            fasta = Path(folder) / "g.fna"
            fasta.write_bytes(">chr1\xa0alpha chromosome 1\nACGT\n>chr2 chromosome 2\nACG\n>chrM\nAC\n".encode())
            summary = host.summarize(fasta)
            self.assertEqual([item.name for item in summary["items"]], ["chr1\xa0alpha", "chr2", "chrM"])
            keep, _ = host.selection(summary, keep_unplaced=False)
            self.assertEqual(host.write_selected(fasta, keep, [], Path(folder) / "s.fna"), {"sequences": 3, "letters": 9})
            with self.assertRaisesRegex(ValueError, "changed while it was read: 1 sequences"):
                host.write_selected(fasta, keep | {"chr9"}, [], Path(folder) / "t.fna")

    def test_a_host_build_stops_at_once_and_leaves_nothing(self):
        # «Stop» was looked at only between samples of a cleaning; a build went on for its hours
        import time
        with tempfile.TemporaryDirectory() as folder:
            fasta = Path(folder) / "g.fna"
            fasta.write_bytes(b">chr1 chromosome 1\nACGT\n>chrM\nAC\n")
            started = time.monotonic()

            def check():
                if time.monotonic() - started > 1.0:
                    raise clean.CleaningError("Stopped")
            with self.assertRaisesRegex(clean.CleaningError, "Stopped"):
                host.build_host(fasta, Path(folder) / "hosts", "x1", organism="x", accession="y", bowtie2_package={},
                                bowtie2_build=[sys.executable, "-c", "import time; time.sleep(600)"], check=check)
            self.assertLess(time.monotonic() - started, 120)
            self.assertEqual(list((Path(folder) / "hosts").iterdir()), [])
            with self.assertRaisesRegex(RuntimeError, r"exit code 3\): .*no memory"):
                host.build_host(fasta, Path(folder) / "hosts", "x1", organism="x", accession="y", bowtie2_package={},
                                bowtie2_build=[sys.executable, "-c", "import sys; print('no memory'); sys.exit(3)"])

    def test_one_damaged_host_folder_does_not_hide_the_others(self):
        with tempfile.TemporaryDirectory() as folder:
            hosts = Path(folder)
            whole = {"schema_version": 1, "kind": "metacleaner-host", "id": "a", "organism": "o", "accession": "c",
                     "kept": "everything", "warnings": [], "selected": {"letters": 3}, "index_bytes": 5}
            for name, text in (("a", json.dumps(whole)), ("b", "[]"), ("c", json.dumps(dict(whole, selected=None))),
                               ("d", json.dumps({k: v for k, v in whole.items() if k != "organism"})), ("e", "{")):
                (hosts / name).mkdir()
                (hosts / name / "host.json").write_text(text, encoding="utf-8")
            self.assertEqual([item["id"] for item in host.list_hosts(hosts)], ["a"])

    def test_a_host_record_that_names_another_index_is_refused(self):
        """The index is the folder's own: another prefix would search another database while every file of this
        one is looked at and its name published as the host."""
        with tempfile.TemporaryDirectory() as folder:
            hosts = Path(folder) / "hosts" / "bee"
            hosts.mkdir(parents=True)
            (hosts / "host.1.bt2").write_bytes(b"index")
            whole = {"schema_version": host.SCHEMA, "kind": "metacleaner-host", "id": "bee", "index_prefix": "host",
                     "index_files": {"host.1.bt2": host.sha256(hosts / "host.1.bt2")}}
            (hosts / "host.json").write_text(json.dumps(whole), encoding="utf-8")
            self.assertEqual(host.load_host(hosts)["id"], "bee")
            for wrong in (dict(whole, index_prefix="../other/host"), dict(whole, index_files={})):
                (hosts / "host.json").write_text(json.dumps(wrong), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "does not name this folder's own index"):
                    host.load_host(hosts)
                self.assertEqual(host.load_host(hosts, verify=False)["id"], "bee")

    def test_what_goes_wrong_is_said_in_words_with_its_exit_code(self):
        # a file cut short or a full disk ended the program with a traceback
        import contextlib
        import io
        from metapool.cleaner import cli
        cases = ((OSError(28, "No space left on device"), 1, "No space left"), (EOFError("Compressed file ended"), 1, "ended"),
                 (ValueError("not a FASTA file"), 2, "not a FASTA"), (KeyboardInterrupt(), 130, "Stopped as requested"))
        for error, code, words in cases:
            said = io.StringIO()
            with self.subTest(error=error), contextlib.redirect_stderr(said), \
                    mock.patch.object(cli, "command_hosts", side_effect=error):
                self.assertEqual(cli.main(["hosts"]), code)
            self.assertIn(words, said.getvalue())

    def test_ctrl_c_stops_a_cleaning_and_twice_ends_it(self):
        import contextlib
        import io
        import signal
        from metapool.cleaner import cli
        self.addCleanup(cli.STOP.clear)

        def cleaning(args):
            signal.raise_signal(signal.SIGINT)
            raise clean.CleaningError("Bowtie2 stopped after 7 reads (exit code -2)")  # it gets the Ctrl+C as well

        def deaf(args):
            signal.raise_signal(signal.SIGINT)
            signal.raise_signal(signal.SIGINT)
            raise AssertionError("not reached")
        before = signal.getsignal(signal.SIGINT)
        for work in (cleaning, deaf):
            cli.STOP.clear()
            said = io.StringIO()
            with contextlib.redirect_stderr(said), mock.patch.object(cli, "command_hosts", work):
                self.assertEqual(cli.main(["hosts"]), 130, work.__name__)
            self.assertTrue(cli.STOP.is_set())
            self.assertIn("Stopped as requested", said.getvalue())
        self.assertEqual(signal.getsignal(signal.SIGINT), before)

    def test_unsafe_label_characters_become_underscores_and_plain_labels_stay(self):
        from metapool.cleaner.cli import file_label, output_name
        with tempfile.TemporaryDirectory() as folder:
            reads = Path(folder) / "reads.fq"
            reads.write_bytes(b"@r1\nACGT\n+\nIIII\n")
            self.assertEqual(output_name("S1 (2)", "R1", reads, "clean"), "S1 (2)_R1.clean.fq.gz")
            self.assertEqual(output_name("fish/gill: day 1?", "R1", reads, "clean"), "fish_gill_ day 1__R1.clean.fq.gz")
            self.assertEqual(output_name('a\\b*c"d<e>f|g', "", reads, "host"), "a_b_c_d_e_f_g.host.fq.gz")
        self.assertEqual(file_label("..."), "sample")
        self.assertEqual(file_label(" рыба\tжабры "), "рыба_жабры")
        for label in ("x/y", "C:\\z", "a\x00b"):
            self.assertNotRegex(file_label(label), r'[\\/:*?"<>|\x00-\x1f]')
        # names of Windows' devices: a control sample may well be «con»
        self.assertEqual([file_label(label) for label in ("con", "Con.1", "NUL", "com1 .x", "control", "con 1", "a.con", "com", "com10")],
                         ["con_", "Con_.1", "NUL_", "com1_ .x", "control", "con 1", "a.con", "com", "com10"])
        # the name of a file has 255 bytes in Linux, and one letter is not always one byte
        self.assertEqual((file_label("x" * 190), file_label("улей" * 40), file_label("x" * 199 + " улей")), ("x" * 190, "улей" * 25, "x" * 199))


class FinishedFolderTests(unittest.TestCase):
    """A finished cleaning and a program that has a file of it open: Windows does not rename the folder meanwhile."""

    def setUp(self):
        from metapool.cleaner import cli
        self.cli = cli
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(cli.STOP.clear)
        self.root = Path(folder.name)
        self.out = self.root / "cleaned"
        (self.root / "hosts" / "bee").mkdir(parents=True)
        (self.root / "hosts" / "bee" / "host.json").write_text("{}")
        (self.root / "S1.fq").write_text("@r1\nACGT\n+\nIIII\n")
        manifest = {"id": "bee", "index_bytes": 1, "index_prefix": "bee", "warnings": []}

        def cleaned(argv, first, second, out1, out2, *, stderr_path, **_):
            out1.write_bytes(b"the cleaned reads")
            stderr_path.write_text("")
            return {"pair_rule": None, "short_read_rule": None, "too_short_to_judge": 0, "records": 2, "removed": 1, "kept": 1,
                    "bowtie2_summary": ""}
        for owner, name, value in ((cli, "linux_path", Path), (cli, "read_samples", lambda _: ([(self.root / "S1.fq", None)], ["S1"])),
                                   (cli, "bowtie2_package", lambda: (self.root, {})), (cli, "hosts_folder", lambda _: self.root / "hosts"),
                                   (cli, "available_mb", lambda: 10 ** 6), (cli.host, "load_host", lambda _: manifest),
                                   (cli.host, "search_memory_mb", lambda *_: 1), (cli.clean, "clean_sample", cleaned),
                                   (cli.os, "fsync", lambda _: None),       # Linux's code; Windows wants a file open for writing
                                   (cli.time, "sleep", lambda _: self.slept())):
            patcher = mock.patch.object(owner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.sleeps = 0

    def slept(self) -> None:
        self.sleeps += 1

    def run_cleaning(self, held: int, *, per_sample: bool = True) -> tuple[int, str, str]:
        """``held``: how many times Windows says that a file is open."""
        import contextlib
        import io
        rename, left = self.cli.rename_new, [held]

        def refusing(source, target):
            if left[0]:
                left[0] -= 1
                raise PermissionError(13, "Permission denied")
            rename(source, target)
        said, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(errors), mock.patch.object(self.cli, "rename_new", refusing):
            code = self.cli.main(["clean", "--host", "bee", "-1", "S1.fq", "--out", str(self.out), *(["--per-sample"] if per_sample else [])])
        return code, said.getvalue(), errors.getvalue()

    def test_it_waits_and_gets_its_name(self):
        for per_sample in (True, False):
            with self.subTest(per_sample=per_sample):
                self.sleeps, self.out = 0, self.root / f"cleaned-{per_sample}"
                code, said, errors = self.run_cleaning(3, per_sample=per_sample)
                self.assertEqual((code, errors, self.sleeps, said.count("Another program holds a file")), (0, "", 3, 3))
                folder = next(self.out.iterdir()) if per_sample else self.out
                self.assertEqual(sorted(path.name for path in folder.iterdir()), ["S1.clean.fq.gz", "cleaning.json"])
                self.assertEqual([path.name for path in self.root.glob("**/.*")], [])

    def test_a_stop_while_the_last_reads_are_written_publishes_nothing(self):
        """The stop came after the alignment, between the last check and the folder's name."""
        from metapool.cleaner import clean as cleaning
        before = cleaning.clean_sample

        def stopping(*argv, **more):
            found = before(*argv, **more)
            self.cli.STOP.set()          # Ctrl+C, or the window's Stop, at this very moment
            return found
        for per_sample in (True, False):
            with self.subTest(per_sample=per_sample), mock.patch.object(self.cli.clean, "clean_sample", stopping):
                self.cli.STOP.clear()
                self.out = self.root / f"stopped-{per_sample}"
                code, said, errors = self.run_cleaning(0, per_sample=per_sample)
                self.assertEqual(code, 2)       # 130 is for a signal; the window's Stop comes another way
                self.assertIn("Stopped as requested", errors.getvalue() if hasattr(errors, "getvalue") else errors)
                self.assertFalse(self.out.exists() and any(self.out.iterdir()))
                self.assertEqual([path.name for path in self.root.glob("**/.*")], [])

    def test_a_name_another_cleaning_took_meanwhile(self):
        """The folder was free at the beginning, and hours of cleaning went with «Directory not empty»."""
        rename = self.cli.rename_new

        def taken(source, target):
            if not Path(target).exists() and not self.sleeps:
                self.sleeps = 1
                Path(target).mkdir()
                (Path(target) / "theirs").touch()
            rename(source, target)
        for per_sample in (True, False):
            self.sleeps, self.out = 0, self.root / f"cleaned-{per_sample}"
            with self.subTest(per_sample=per_sample), mock.patch.object(self.cli, "rename_new", taken), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as errors:
                code = self.cli.main(["clean", "--host", "bee", "-1", "S1.fq", "--out", str(self.out), *(["--per-sample"] if per_sample else [])])
                whole = [folder for folder in (self.out if per_sample else self.root).iterdir() if (folder / "S1.clean.fq.gz").is_file()]
                self.assertEqual([sorted(path.name for path in folder.iterdir()) for folder in whole], [["S1.clean.fq.gz", "cleaning.json"]])
                if per_sample:
                    self.assertEqual(code, 0)
                    self.assertRegex(whole[0].name, r"^S1_\d{8}-\d{6}_2$")
                else:
                    self.assertEqual(code, 2)
                    self.assertIn(f"a folder {self.out} has appeared since the beginning. They are whole, in {whole[0]}: give this", errors.getvalue())
                    self.assertEqual([path.name for path in self.out.iterdir()], ["theirs"])
                    whole[0].joinpath("S1.clean.fq.gz").unlink()

    def test_two_samples_whose_files_would_have_one_name(self):
        """In the one folder of all samples the second of them ended the cleaning, and what was cleaned was deleted."""
        labels = ["a/b", "a:b", "Bee", "bee", "a_b (2)"]
        with mock.patch.object(self.cli, "read_samples", lambda _: ([(self.root / "S1.fq", None)] * len(labels), labels)), \
                mock.patch("sys.stdout"):
            self.assertEqual(self.cli.main(["clean", "--host", "bee", "--samples", "table.tsv", "--out", str(self.out)]), 0)
        found = json.loads((self.out / "cleaning.json").read_text(encoding="utf-8"))["samples"]
        self.assertEqual([(sample["label"], sample["outputs"][0]["file"]) for sample in found], [
            ("a/b", "a_b.clean.fq.gz"), ("a:b", "a_b (3).clean.fq.gz"), ("Bee", "Bee.clean.fq.gz"), ("bee", "bee (2).clean.fq.gz"),
            ("a_b (2)", "a_b (2).clean.fq.gz")])
        self.assertEqual(sorted(path.name for path in self.out.iterdir()),
                         sorted(["cleaning.json", *(sample["outputs"][0]["file"] for sample in found)]))

    def test_a_pair_and_a_single_file_that_would_have_one_name_are_refused_before_the_work(self):
        reads = [(self.root / "S1.fq", self.root / "S1.fq"), (self.root / "S1.fq", None)]
        with mock.patch.object(self.cli, "read_samples", lambda _: (reads, ["S", "s_r1"])), mock.patch("sys.stdout"), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as errors:
            self.assertEqual(self.cli.main(["clean", "--host", "bee", "--samples", "table.tsv", "--out", str(self.out)]), 2)
        self.assertIn("The samples 'S' and 's_r1' would both have a file 's_r1'", errors.getvalue())
        self.assertFalse(self.out.exists())

    def test_after_a_minute_the_reads_stay_whole_and_the_message_says_where(self):
        code, _, errors = self.run_cleaning(10 ** 6)
        self.assertEqual((code, self.sleeps), (2, 2 * self.cli.HELD))
        folder, = self.out.iterdir()
        self.assertIn(f"They are whole, in {folder}: rename this folder", errors)
        self.assertEqual(sorted(path.name for path in folder.iterdir()), ["S1.clean.fq.gz", "cleaning.json"])
        self.assertEqual((folder / "S1.clean.fq.gz").read_bytes(), b"the cleaned reads")

    def test_stop_ends_the_waiting_and_leaves_nothing(self):
        def stop():
            self.sleeps += 1
            self.cli.STOP.set()
        self.slept = stop
        code, _, errors = self.run_cleaning(10 ** 6)
        self.assertEqual((code, self.sleeps, list(self.out.iterdir())), (2, 1, []))
        self.assertIn("nothing unfinished was published", errors)


class WindowSourceTests(unittest.TestCase):
    """The window runs the runtime's MetaCleaner only when it is this folder's own."""

    def test_an_older_or_missing_runtime_cleaner_runs_this_folders_code(self):
        import shutil
        import subprocess
        from metapool.cleaner.gui import SCRIPT
        bash = shutil.which("bash")
        if bash is None or "system32" in bash.lower():  # the WSL launcher is not a POSIX bash here
            self.skipTest("no POSIX bash")
        with tempfile.TemporaryDirectory() as folder:
            runtime, here = Path(folder) / "runtime-v9", Path(folder) / "MetaPool"
            launcher = runtime / "runtime" / "python" / "launch-python"
            launcher.parent.mkdir(parents=True)
            launcher.write_bytes(b'#!/bin/sh\necho "$PYTHONPATH|$*"\n')
            launcher.chmod(0o755)
            mine = here / "src" / "metapool" / "cleaner"
            mine.mkdir(parents=True)
            (mine / "cli.py").write_text("per_sample = True\n", encoding="utf-8")
            (mine / "__pycache__").mkdir()
            (mine / "__pycache__" / "cli.cpython-312.pyc").write_bytes(b"\0")

            def chosen():
                result = subprocess.run([bash, "-c", SCRIPT, "bash", runtime.as_posix(), here.as_posix(),
                                         "clean", "--per-sample"], capture_output=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                source, arguments = result.stdout.decode().strip().split("|")
                self.assertTrue(arguments.endswith("--runtime " + runtime.as_posix() + " clean --per-sample"))
                return source

            self.assertEqual(chosen(), here.as_posix() + "/src")  # a runtime before MetaCleaner
            theirs = runtime / "src" / "metapool" / "cleaner"
            theirs.mkdir(parents=True)
            (theirs / "cli.py").write_text("per_sample = False\n", encoding="utf-8")
            self.assertEqual(chosen(), here.as_posix() + "/src")  # an older MetaCleaner
            (theirs / "cli.py").write_text("per_sample = True\n", encoding="utf-8")
            self.assertEqual(chosen(), runtime.as_posix() + "/src")  # the same one: the runtime's copy
            (theirs / "extra.py").write_text("", encoding="utf-8")
            self.assertEqual(chosen(), here.as_posix() + "/src")  # a module this folder does not have

    def test_a_finished_command_exits_cleanly_while_the_window_keeps_stdin_open(self):
        """The --stop-on-eof watcher must not hold sys.stdin's lock at exit (Python aborted with
        134 after a finished host build or cleaning, and the window said «Not done»)."""
        import subprocess
        import threading
        source = str(Path(__file__).resolve().parents[2] / "src")
        # -c, not PYTHONPATH: the bundled Windows Python ignores the variable (its ._pth file)
        start = ("import sys; sys.path.insert(0, sys.argv[1]); from metapool.cleaner.cli import main; "
                 "raise SystemExit(main(sys.argv[2:]))")
        with tempfile.TemporaryDirectory() as folder:
            for attempt in range(5):  # the abort needs the watcher to be inside its read: repeat
                process = subprocess.Popen([sys.executable, "-B", "-c", start, source, "--hosts", folder,
                                            "--json-progress", "--stop-on-eof", "hosts", "--json"],
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                # Both pipes read at once and the wait bounded, stdin left open: a command that hangs at its
                # exit fails here in two minutes instead of holding the CI job
                read: dict[str, bytes] = {}
                readers = [threading.Thread(target=lambda key=key, stream=stream: read.__setitem__(key, stream.read()),
                                            daemon=True)
                           for key, stream in (("out", process.stdout), ("err", process.stderr))]
                for reader in readers:
                    reader.start()
                try:
                    try:
                        code = process.wait(timeout=120)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(30)
                        self.fail(f"the command did not exit in 120 s with stdin open (attempt {attempt})")
                finally:
                    for reader in readers:
                        reader.join(30)
                    for stream in (process.stdin, process.stdout, process.stderr):
                        stream.close()
                self.assertEqual((code, read.get("out", b"").strip(), read.get("err")), (0, b"[]", b""), attempt)


if __name__ == "__main__":
    unittest.main()
