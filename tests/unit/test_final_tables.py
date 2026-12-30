"""The tables of a finished search, made several at a time (runtime/final_tables.py)."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from metapool.platform.process import HELPER_MARK, ProcessCancelled
from metapool.results import kaiju_outputs
from metapool.results.kaiju_outputs import PinnedPackage, Postprocess, PostprocessError
from metapool.results.report import ReportError
from metapool.runtime import helpers
from metapool.runtime.final_tables import FinalTables, plan, write_tables

LINUX = sys.platform == "linux"
# Stands in for a program of Kaiju's: writes what it was given and the file it read, and says so on stderr.
PROGRAM = """#!/bin/sh
name=${0##*/}; given="$*"; out=; in=
while [ $# -gt 0 ]; do
  case $1 in -o) out=$2; shift;; -i) in=$2; shift;; esac
  last=$1; shift
done
[ -f "$(dirname "$0")/../slow" ] && sleep 30
echo "$name reads the taxonomy" >&2
if [ "$name" = kaiju2krona ]; then echo "$(wc -l < "$in")	All" > "$out"
else { echo "$name"; cat "${in:-$last}"; } > "$out"; fi
grep -q refused "${in:-$last}" && { echo "Error: refused" >&2; exit 3; }
exit 0
"""
CHART = """my $out; my @data;
for (0 .. $#ARGV) { $out = $ARGV[$_ + 1] if $ARGV[$_] eq '-o'; push @data, $ARGV[$_] if $ARGV[$_] =~ /kaiju\\.krona/ }
open(my $to, '>', $out); for (@data) { my ($file) = split /,/; open(my $from, '<', $file); print $to "chart\\n", <$from> }
"""


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def package(root: Path, files: dict, manifest_name: str, kind: str) -> PinnedPackage:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        path.chmod(0o755)
    if kind == "krona-tools":
        manifest = {"files": {name: sha(root / name) for name in files}}
    else:
        manifest = {"executables": {Path(name).name: {"path": name, "sha256": sha(root / name)} for name in files},
                    "runtime_files": {}}
    (root / manifest_name).write_text(json.dumps(dict(manifest, schema_version=1, kind=kind)), encoding="utf-8")
    return PinnedPackage(root, manifest_name, sha(root / manifest_name), kind)


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.nodes, self.names = Path(self.temp.name) / "nodes.dmp", Path(self.temp.name) / "names.dmp"
        self.nodes.write_text("x")
        self.names.write_text("x")
        self.enterContext(patch.object(kaiju_outputs, "program_mb", return_value=823.0))  # NCBI's taxonomy
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("METAPOOL_HELPERS", None)

    def plan(self, threads, limit, free=None, *, reads=1_000_000, samples=4, names=True, platform="linux"):
        with patch.object(helpers.sys, "platform", platform):
            return plan(threads, limit, free, reads=reads, samples=samples, nodes=self.nodes,
                        names=self.names if names else None)

    def test_as_many_as_the_processors_and_the_memory_hold(self):
        # (processes, programs at a time in each, programs at a time for the whole batch)
        self.assertEqual(self.plan(16, 204_800, 230_000, reads=11_700_000, samples=8), (9, 2, 8))  # a server of 256 GB
        self.assertEqual(self.plan(8, 4096, 6500), (4, 1, 4))                                      # a laptop
        self.assertEqual(self.plan(2, 204_800), (2, 1, 2))
        self.assertEqual(self.plan(16, 204_800, 3000), (2, 1, 2))      # little is free: not by the limit alone
        self.assertEqual(self.plan(16, 900), (1, 1, 1))                # one after another
        self.assertEqual(self.plan(1, 204_800), (1, 1, 1))
        for threads in (1, 2, 5, 8, 16, 32):
            for limit in (512, 2048, 4096, 8192, 65536):
                for samples in (2, 5, 30):
                    count, programs, alone = self.plan(threads, limit, samples=samples)
                    with self.subTest(threads=threads, limit=limit, samples=samples):
                        self.assertLessEqual(count, min(threads, samples + 1))
                        if count > 1:
                            self.assertLessEqual(count * (160 + programs * 823), limit)
                        if alone > 1:
                            self.assertLessEqual(alone * 823, limit)

    def test_one_process_for_one_sample_and_for_a_small_batch(self):
        self.assertEqual(self.plan(16, 65536, samples=1), (1, 8, 8))
        self.assertEqual(self.plan(16, 65536, reads=100), (1, 8, 8))
        self.assertEqual(self.plan(16, 65536, platform="win32"), (1, 8, 8))

    def test_without_names_only_the_reports_are_made(self):
        self.assertEqual(self.plan(16, 1000, names=False), (5, 1, 1))
        self.assertEqual(self.plan(16, 300, names=False), (1, 1, 1))


class TablesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="metapool-tables-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.nodes, self.names = self.root / "nodes.dmp", self.root / "names.dmp"
        self.nodes.write_text("1\t|\t1\t|\tno rank\t|\n" + "".join(
            f"{taxid}\t|\t1\t|\tspecies\t|\n" for taxid in range(2, 40)), encoding="utf-8")
        self.names.write_text("".join(f"{taxid}\t|\tTaxon {taxid}\t|\t\t|\tscientific name\t|\n"
                                      for taxid in range(1, 40)), encoding="utf-8")
        self.helpers = self.root / "helpers"
        self.postprocess = Postprocess(
            package(self.helpers, {f"bin/{name}": PROGRAM for name in kaiju_outputs.HELPER_TOOLS}, "tools.json",
                    "kaiju-helper-tools"),
            package(self.root / "krona", {"scripts/ImportText.pl": CHART}, "krona.json", "krona-tools"))
        self.enterContext(patch.dict(os.environ, METAPOOL_HELPERS="1"))
        self.told = []

    def results(self, name: str, objects=(300, 500, 1), bad: str = "") -> Path:
        """What a search of a batch leaves: the answers in no order, the reads in theirs. bad: a read name."""
        results = self.root / name
        results.mkdir()
        total, sample, left = sum(objects), 1, list(objects)
        rows = [f"C\tmp{n:012d}\t{2 + n % 38}\t{11 + n % 60}\n" if n % 4 else f"U\tmp{n:012d}\t0\n"
                for n in range(1, total + 1)]
        (results / "classification.tsv").write_text("".join(rows[1::2] + rows[0::2]), encoding="utf-8", newline="\n")
        with (results / "reads.jsonl").open("w", encoding="utf-8", newline="\n") as out:
            for ordinal in range(1, total + 1):
                if not left[0]:
                    left.pop(0)
                    sample += 1
                left[0] -= 1
                row = {"id": f"mp{ordinal:012d}", "ordinal": ordinal, "header1": bad if bad and ordinal == 400 else
                       f"read{ordinal}/1 of {sample}", "header2": None}
                out.write(json.dumps(dict(row, sample=sample) if len(objects) > 1 else row) + "\n")
        return results

    def tables(self, results: Path, objects=(300, 500, 1), **changes) -> FinalTables:
        labels = tuple(f"sample {n}, B" for n in range(1, len(objects) + 1)) if len(objects) > 1 else ("MetaPool one",)
        return FinalTables(**{**dict(
            results=results, profile_mode="mem", paired=False, names=self.names, nodes=self.nodes,
            provenance={"engine": {"build_id": "b"}}, experimental=True, execution_mode="mem_replay",
            postprocess=self.postprocess, taxonomy_cache=self.root / "_taxonomy-cache", labels=labels,
            objects=tuple(objects) if len(objects) > 1 else ()), **changes})

    def write(self, tables: FinalTables, helpers_: int, check=lambda: None, threads=8):
        with patch.dict(os.environ, METAPOOL_HELPERS=str(helpers_)):
            return write_tables(tables, reads=10 ** 6, threads=threads, limit_mb=None, free_mb=None,
                                log=self.root / "helpers.stderr.log", check=check, tell=self.told.append)

    def tree(self, results: Path) -> dict:
        """Every file, with the folder it lies in taken out of the commands recorded there."""
        return {path.relative_to(results).as_posix(): path.read_bytes().replace(str(results).encode(), b"<results>")
                for path in sorted(results.rglob("*")) if path.is_file()}

    def running(self) -> list[str]:
        """Processes that name this test's folder: helpers and programs."""
        found = []
        for path in Path("/proc").iterdir():
            if path.name.isdecimal() and int(path.name) != os.getpid():
                try:
                    arguments = (path / "cmdline").read_bytes()
                except OSError:
                    continue
                if str(self.root).encode() in arguments and (HELPER_MARK.encode() in arguments or b"/bin/" in arguments):
                    found.append(arguments.replace(b"\0", b" ").decode("utf-8", "replace"))
        return found

    @unittest.skipUnless(LINUX, "Kaiju's programs run on Linux")
    def test_helpers_write_the_files_one_process_writes(self):
        first = self.results("one")
        index = self.write(self.tables(first), 1, threads=1)
        expected = self.tree(first)
        self.assertEqual([one["classified"] for one in index["samples"]], [225, 375, 1])
        self.assertEqual(len([name for name in expected if name.startswith("samples/02/")]), 2 + 5 + 8 + 12)
        for count, threads in ((2, 2), (4, 8)):
            with self.subTest(helpers=count):
                results = self.results(f"many{count}")
                self.assertEqual(self.write(self.tables(results), count, threads=threads), index)
                actual = self.tree(results)
                self.assertEqual(list(actual), list(expected))
                self.assertEqual([name for name in expected if actual[name] != expected[name]], [])
        self.assertEqual(self.told, ["Splitting the batch into samples"] * 3)
        commands = json.loads((first / "samples/02/kaiju/provenance.json").read_text(encoding="utf-8"))["commands"]
        self.assertEqual([Path(one["argv"][0]).name for one in commands],
                         ["kaiju-addTaxonNames", *["kaiju2table"] * 6, "kaiju2krona", "perl"])
        self.assertEqual(commands[0]["stderr"], "kaiju-addTaxonNames reads the taxonomy\n")
        self.assertEqual(self.running(), [])

    @unittest.skipUnless(LINUX, "Kaiju's programs run on Linux")
    def test_one_sample_has_its_files_beside_the_report(self):
        results = self.results("single", (120,))
        self.assertIsNone(self.write(self.tables(results, (120,)), 4))
        self.assertTrue((results / "report" / "report.html").is_file())
        self.assertTrue((results / "kaiju" / "krona.html").is_file())
        self.assertFalse((results / "samples").exists())
        self.assertEqual(self.told, ["Writing Kaiju files, summaries and Krona"])

    def test_without_helper_programs_only_the_reports_are_made(self):
        for count in (1, 3):
            with self.subTest(helpers=count):
                results = self.results(f"reports{count}")
                index = self.write(self.tables(results, postprocess=None), count)
                self.assertEqual(len(index["samples"]), 3)
                self.assertFalse((results / "samples/01/kaiju").exists())
                self.assertTrue((results / "batch/compare_species.tsv").is_file())
                whole = json.loads((results / "report/summary.json").read_text(encoding="utf-8"))
                for number in ("01", "02", "03"):       # a sample's own record says of the search what the batch's does
                    one = json.loads((results / f"samples/{number}/report/summary.json").read_text(encoding="utf-8"))
                    self.assertEqual((one["execution_mode"], one["experimental_partitioned"]),
                                     (whole["execution_mode"], whole["experimental_partitioned"]))
                    self.assertEqual(one["experimental_partitioned"], True)

    @unittest.skipUnless(LINUX, "Kaiju's programs run on Linux")
    def test_a_program_that_fails_in_one_sample_ends_the_job(self):
        for count in (1, 4):
            with self.subTest(helpers=count):
                results = self.results(f"bad{count}", bad="refused")
                with self.assertRaisesRegex(PostprocessError, r"(?s)kaiju-addTaxonNames failed \(3\): .*Error: refused"):
                    self.write(self.tables(results), count)
                self.assertFalse((results / "batch" / "samples.json").exists())
                self.assertEqual(self.running(), [])

    @unittest.skipUnless(LINUX, "helpers run on Linux")
    def test_a_report_that_is_refused_ends_the_job(self):
        results = self.results("cut")
        with (results / "classification.tsv").open("a", encoding="utf-8", newline="\n") as out:
            out.write("U\tmp000000000005\t0\n")
        with self.assertRaisesRegex(ReportError, "Unknown or duplicate result ID mp000000000005"):
            self.write(self.tables(results), 4)
        self.assertEqual(self.running(), [])

    @unittest.skipUnless(LINUX, "helpers run on Linux")
    def test_a_taxonomy_that_is_refused_is_named_as_by_the_report(self):
        self.nodes.write_text("nothing of a taxonomy\n", encoding="utf-8")
        for count in (1, 4):
            with self.subTest(helpers=count), self.assertRaisesRegex(ReportError, "Malformed nodes.dmp line 1"):
                self.write(self.tables(self.results(f"dmp{count}")), count)

    @unittest.skipUnless(LINUX, "Kaiju's programs run on Linux")
    def test_a_stop_while_programs_run_leaves_none(self):
        (self.helpers / "slow").write_text("")  # each takes 30 seconds now
        (self.helpers / "slow").chmod(0o600)
        manifest = json.loads((self.helpers / "tools.json").read_text(encoding="utf-8"))
        manifest["runtime_files"] = {"slow": {"path": "slow", "sha256": sha(self.helpers / "slow")}}
        (self.helpers / "tools.json").write_text(json.dumps(manifest), encoding="utf-8")
        postprocess = Postprocess(PinnedPackage(self.helpers, "tools.json", sha(self.helpers / "tools.json"),
                                                "kaiju-helper-tools"), self.postprocess.krona)
        for count in (1, 4):
            with self.subTest(helpers=count):
                begun, seen = time.monotonic(), []

                def check():
                    if time.monotonic() - begun > 3:
                        seen.append(len(self.running()))
                        raise ProcessCancelled("Analysis was cancelled")
                with self.assertRaises(ProcessCancelled):
                    self.write(self.tables(self.results(f"stop{count}"), postprocess=postprocess), count, check)
                self.assertGreater(seen[0], 2)  # it was stopped while programs ran
                self.assertLess(time.monotonic() - begun, 20)
                self.assertEqual(self.running(), [])


if __name__ == "__main__":
    unittest.main()
