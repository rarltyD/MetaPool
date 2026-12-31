import hashlib
import html
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)
from metapool.results import kaiju_outputs
from metapool.results.kaiju_outputs import (PinnedPackage, Postprocess, PostprocessError, build_batch_outputs,
                                            build_kaiju_outputs, chart_label, chart_middle, chart_sample, chart_sets, draws_charts,
                                            program_mb, programs_at_once, run_programs, write_kaiju_out)
from metapool.results.report import build_report


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_helpers(root: Path) -> PinnedPackage:
    executables = {}
    for name in ("kaiju2table", "kaiju-addTaxonNames", "kaiju2krona", "kaiju-multi"):
        path = root / "bin" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n", encoding="utf-8")
        executables[name] = {"path": "bin/" + name, "sha256": sha(path)}
    (root / "LICENSE").write_text("GPL", encoding="utf-8")
    manifest = {"schema_version": 1, "kind": "kaiju-helper-tools", "executables": executables,
                "runtime_files": {"LICENSE": {"path": "LICENSE", "sha256": sha(root / "LICENSE")}}}
    (root / "tools.json").write_text(json.dumps(manifest), encoding="utf-8")
    return PinnedPackage(root, "tools.json", sha(root / "tools.json"), "kaiju-helper-tools")


def make_krona(root: Path) -> PinnedPackage:
    script = root / "scripts/ImportText.pl"
    script.parent.mkdir(parents=True)
    script.write_text("print 1;\n", encoding="utf-8")
    (root / "krona.json").write_text(json.dumps({"schema_version": 1, "kind": "krona-tools",
                                                 "files": {"scripts/ImportText.pl": sha(script)}}), encoding="utf-8")
    return PinnedPackage(root, "krona.json", sha(root / "krona.json"), "krona-tools")


class Ended:
    """A program that has run: what `_start` returns to run_programs."""

    def __init__(self, returncode=0):
        self.returncode = returncode

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode


class KaijuOutputTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="MetaPool kaiju # ")
        self.root = Path(self.temp.name)
        self.metadata = self.root / "reads.jsonl"
        headers = ["read1/1 extra", "read2 1:N:0", "dup", "dup"]
        self.metadata.write_text("".join(json.dumps({"id": f"mp{i}", "ordinal": i, "header1": h, "header2": None}) + "\n"
                                         for i, h in enumerate(headers, 1)), encoding="utf-8")
        # Thread order, not input order, as multi-threaded Kaiju writes it.
        self.classification = self.root / "classification.tsv"
        self.classification.write_text("C\tmp3\t20\t31\nU\tmp2\t0\nC\tmp1\t10\t40\nC\tmp4\t10\t33\n", encoding="utf-8")
        self.nodes = self.root / "nodes.dmp"
        self.nodes.write_text("1\t|\t1\t|\tno rank\t|\n10\t|\t1\t|\tspecies\t|\n20\t|\t1\t|\tspecies\t|\n", encoding="utf-8")
        self.names = self.root / "names.dmp"
        self.names.write_text("10\t|\tA\t|\t\t|\tscientific name\t|\n20\t|\tB\t|\t\t|\tscientific name\t|\n", encoding="utf-8")
        self.report = build_report(self.classification, self.metadata, self.root / "report", profile_mode="mem",
                                   paired=False, names=self.names, nodes=self.nodes)

    def tearDown(self):
        self.temp.cleanup()

    def test_kaiju_out_uses_input_order_and_kaiju_name_normalisation(self):
        out = self.root / "kaiju.out"
        self.assertEqual(write_kaiju_out(self.report / "results.sqlite", out, lambda: None), 4)
        self.assertEqual(out.read_text(encoding="utf-8"),
                         "C\tread1\t10\t40\nU\tread2\t0\nC\tdup\t20\t31\nC\tdup\t10\t33\n")

    def test_pinned_packages_detect_changes_and_extra_files(self):
        helpers = make_helpers(self.root / "helpers")
        helpers.verify()
        (self.root / "helpers/bin/kaiju2table").write_text("#!/bin/sh\necho changed\n", encoding="utf-8")
        with self.assertRaisesRegex(PostprocessError, "file changed"):
            helpers.verify()
        krona = make_krona(self.root / "krona")
        krona.verify()
        (self.root / "krona/extra.js").write_text("x", encoding="utf-8")
        with self.assertRaisesRegex(PostprocessError, "file set"):
            krona.verify()
        with self.assertRaisesRegex(PostprocessError, "manifest changed"):
            PinnedPackage(self.root / "krona", "krona.json", "0" * 64, "krona-tools").verify()

    def test_folder_assembly_commands_and_provenance(self):
        postprocess = Postprocess(make_helpers(self.root / "helpers"), make_krona(self.root / "krona"))
        calls = []

        def fake_start(argv, cwd, errors):
            calls.append(argv)
            output = argv[argv.index("-o") + 1]
            # Krona data: 3 of 4 objects charted (one unnamed-taxid object skipped).
            Path(output).write_text("2\tA\n1\tUnclassified\n" if output.endswith(".krona") else "ok\n", encoding="utf-8")
            errors.write(f"said {len(calls)}\r\n".encode())
            return Ended()

        with patch("metapool.results.kaiju_outputs._start", side_effect=fake_start):
            provenance = build_kaiju_outputs(self.root / "kaiju", report=self.report, classification=self.classification,
                                             metadata=self.metadata, nodes=self.nodes, names=self.names,
                                             postprocess=postprocess, label="sample, R1\n")
        names = [Path(argv[0]).name for argv in calls]
        self.assertEqual(names, ["kaiju-addTaxonNames"] + ["kaiju2table"] * 6 + ["kaiju2krona", "perl"])
        self.assertIn("-u", calls[7])
        self.assertEqual(calls[8][calls[8].index("-n") + 1], "sample R1")
        self.assertEqual(provenance["commands"],
                         [{"argv": argv, "cwd": None, "returncode": 0, "stderr": f"said {number}\n"}
                          for number, argv in enumerate(calls, 1)])
        self.assertEqual(provenance["objects"], 4)
        self.assertEqual(set(provenance["files"]), {"kaiju.out", "kaiju.names.out", "kaiju.krona", "krona.html",
                                                    *(f"summary_{r}.tsv" for r in ("phylum", "class", "order", "family",
                                                                                   "genus", "species"))})
        self.assertEqual(provenance["krona_objects_missing_unnamed_taxid"], 1)
        self.assertIn("NOTE: 1 objects are missing from the Krona chart",
                      (self.root / "kaiju/README.txt").read_text(encoding="utf-8"))

    def test_failed_helper_stops_with_its_message(self):
        postprocess = Postprocess(make_helpers(self.root / "helpers"))

        def failing(argv, cwd, errors):
            errors.write(b"Error: bad taxonomy")
            return Ended(1)
        with patch("metapool.results.kaiju_outputs._start", side_effect=failing):
            with self.assertRaisesRegex(PostprocessError, r"kaiju-addTaxonNames failed \(1\): Error: bad taxonomy"):
                build_kaiju_outputs(self.root / "kaiju", report=self.report, classification=self.classification,
                                    metadata=self.metadata, nodes=self.nodes, names=self.names,
                                    postprocess=postprocess, label="x")

    def test_the_files_of_a_batch_are_made_beside_the_samples(self):
        postprocess, calls = Postprocess(make_helpers(self.root / "helpers"), make_krona(self.root / "krona")), []

        def fake_start(argv, cwd, errors):
            calls.append((Path(argv[0]).name, cwd, argv[-2:]))
            Path(argv[argv.index("-o") + 1]).write_text("ok\n", encoding="utf-8")
            return Ended()
        with patch("metapool.results.kaiju_outputs._start", side_effect=fake_start):
            provenance = build_batch_outputs(self.root / "batch", samples_root=self.root, nodes=self.nodes,
                                             samples=[("01", "one"), ("02", "two, again")], names=self.names,
                                             postprocess=postprocess, at_once=3)
        self.assertEqual(calls, [("kaiju2table", self.root, ["01/kaiju/kaiju.out", "02/kaiju/kaiju.out"])] * 6
                         + [("perl", self.root, ["01/kaiju/kaiju.krona,one", "02/kaiju/kaiju.krona,two again"])])
        self.assertEqual([one["cwd"] for one in provenance["commands"]], [str(self.root)] * 7)
        self.assertEqual(list(provenance["files"])[-1], "krona.html")

    def test_as_many_programs_at_a_time_as_the_memory_and_the_processors_allow(self):
        need = program_mb(self.nodes, self.names)
        for processors, memory, expected in ((16, None, 8), (3, None, 3), (16, need * 4.5, 4), (16, need / 2, 1),
                                             (1, need * 100, 1), (0, None, 1)):
            with self.subTest(processors=processors, memory=memory):
                self.assertEqual(programs_at_once(self.nodes, self.names, processors=processors, memory_mb=memory),
                                 expected)

    def test_a_linux_without_perl_or_its_modules_draws_no_charts(self):
        ended = lambda code: patch.object(kaiju_outputs.subprocess, "run", return_value=subprocess.CompletedProcess([], code))
        for code, drawn in ((0, True), (2, False), (127, False)):
            with ended(code) as run:
                self.assertIs(draws_charts(self.root), drawn)
                self.assertEqual(run.call_args[0][0], ["/usr/bin/perl", str(self.root / "scripts/ImportText.pl")])
        for error in (FileNotFoundError(), PermissionError(), subprocess.TimeoutExpired("perl", 60)):
            with patch.object(kaiju_outputs.subprocess, "run", side_effect=error):
                self.assertFalse(draws_charts(self.root))

    @unittest.skipUnless(Path(kaiju_outputs.PERL).is_file(), "needs perl")
    def test_perl_itself_says_whether_it_has_the_modules(self):
        script = self.root / "scripts/ImportText.pl"
        script.parent.mkdir(parents=True)
        for text, drawn in (("use File::Basename; print 1;\n", True), ("use No::Such::Module; print 1;\n", False)):
            script.write_text(text, encoding="utf-8")
            self.assertIs(draws_charts(self.root), drawn)

    def test_chart_label_cannot_split_krona_dataset_arguments(self):
        self.assertEqual(chart_label("a,b\tc"), "a b c")
        self.assertEqual(chart_label(",,,"), "sample")

    def test_any_name_of_a_sample_can_stand_in_a_chart(self):
        """What KronaTools' page makes of it: an attribute for the middle, twice read HTML for a data set."""
        for name in ('5" core', '"in quotes"', "<b>&amp;", "bees & wasps", "Bob's", "улей 1", 'a "b" <c> & d'):
            middle, given = chart_middle(name), chart_sample(name)
            self.assertNotRegex(middle, '["<>]')
            self.assertEqual(html.unescape(middle), name)
            self.assertNotRegex(given, '[",]')
            page = given.replace("<", "&amp;lt;").replace(">", "&amp;gt;")      # KronaTools' own part (parseDataset)
            self.assertEqual(html.unescape(html.unescape(page)), name)
        self.assertEqual((chart_middle("bee 1"), chart_sample("bee 1")), ("bee 1", "bee 1"))
        self.assertEqual(html.unescape(chart_middle('"' * 100)), '"' * 80)

    def test_every_data_set_of_a_chart_has_a_name_of_its_own(self):
        """A chart's name holds no comma and no more than 80 letters: two samples would be one name in its list."""
        self.assertEqual(chart_sets(["River, East", "River East", "water", "River  East"]),
                         ["River East", "River East (2)", "water", "River East (3)"])
        self.assertEqual(chart_sets(["a" * 90 + "one", "a" * 90 + "two"]), ["a" * 80, "a" * 80 + " (2)"])
        self.assertEqual(chart_sets(["S", "S", "S (2)"]), ["S", "S (3)", "S (2)"])
        self.assertEqual(chart_sets([]), [])


class RunProgramsTests(unittest.TestCase):
    """run_programs with programs that really run: this Python, told how long to take and how to end."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="metapool-programs-")
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.started = []

        def start(argv, cwd, errors):
            process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors, cwd=cwd)
            self.started.append(process)
            return process
        self.enterContext(patch.object(kaiju_outputs, "_start", side_effect=start))

    def program(self, name: str, seconds: float = 0.0, code: int = 0) -> list[str]:
        """Writes when it began and ended into `name`, says its name and ends with `code`."""
        return [sys.executable, "-I", "-S", "-c",
                "import sys, time\n"
                "began = time.time(); time.sleep(float(sys.argv[2]))\n"
                "open(sys.argv[1], 'w').write(f'{began} {time.time()}')\n"
                "sys.stderr.write('this is ' + sys.argv[4]); sys.exit(int(sys.argv[3]))",
                str(self.folder / name), str(seconds), str(code), name]

    def at_once(self, names) -> int:
        """The most of them that ran at the same moment."""
        times = [tuple(map(float, (self.folder / name).read_text().split())) for name in names]
        return max(sum(begin <= moment < end for begin, end in times) for moment, _ in times)

    def test_several_run_at_a_time_and_are_recorded_in_their_order(self):
        names = ["a", "b", "c", "d", "e", "f"]
        programs = [self.program(name, 0.6 if name in "ad" else 0.3) for name in names]
        for limit in (1, 3):
            with self.subTest(at_once=limit):
                commands = [{"argv": ["before"]}]
                run_programs(programs, commands, lambda: None, at_once=limit)
                self.assertEqual([one["argv"] for one in commands[1:]], programs)
                self.assertEqual([one["stderr"] for one in commands[1:]], ["this is " + name for name in names])
                self.assertEqual(self.at_once(names), limit)

    def test_a_failure_stops_those_after_it_and_waits_for_those_before(self):
        programs = [self.program("first", 0.8), self.program("second", 0.0, 3), self.program("third", 300),
                    self.program("fourth", 0)]
        begun = time.monotonic()
        with self.assertRaisesRegex(PostprocessError, r"failed \(3\): this is second"):
            run_programs(programs, [], lambda: None, at_once=3)
        self.assertLess(time.monotonic() - begun, 120)
        self.assertTrue((self.folder / "first").exists())      # it had begun before and ended by itself
        self.assertFalse((self.folder / "third").exists())     # stopped
        self.assertEqual(len(self.started), 3)                 # the fourth was never started
        self.assertTrue(all(one.poll() is not None for one in self.started))

    def test_of_two_failures_the_first_in_order_is_named(self):
        programs = [self.program("slow", 0.8, 4), self.program("quick", 0.0, 5)]
        with self.assertRaisesRegex(PostprocessError, r"failed \(4\): this is slow"):
            run_programs(programs, [], lambda: None, at_once=2)

    def test_a_stop_ends_the_programs_that_run(self):
        begun = time.monotonic()

        def check():
            if len(self.started) == 2 and time.monotonic() - begun > 0.5:
                raise RuntimeError("stopped by the user")
        with self.assertRaisesRegex(RuntimeError, "stopped by the user"):
            run_programs([self.program(name, 300) for name in "abc"], [], check, at_once=2)
        self.assertLess(time.monotonic() - begun, 120)
        self.assertEqual(len(self.started), 2)
        self.assertTrue(all(one.poll() is not None for one in self.started))

    def test_a_program_that_takes_too_long_is_ended(self):
        with patch.object(kaiju_outputs, "PROGRAM_SECONDS", 0.5), self.assertRaises(subprocess.TimeoutExpired):
            run_programs([self.program("long", 30)], [], lambda: None)
        self.assertIsNotNone(self.started[0].poll())

    def test_one_that_does_not_start_ends_the_others(self):
        with self.assertRaises(OSError):
            run_programs([self.program("long", 30), [str(self.folder / "there is no such program")]], [], lambda: None,
                         at_once=2)
        self.assertIsNotNone(self.started[0].poll())


if __name__ == "__main__":
    unittest.main()
