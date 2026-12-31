"""A Greedy chunk's input written by `mpgreedy prepare` (results/greedy_native.native_prepare).

The bytes themselves are compared with the Python's in WSL (tests/runtime/check_native_prepare.py); these tests
pin the call, the refusal that hands the chunk back to the Python, and the build IDs that carry the command.
"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
from metapool.core.models import KaijuProfile  # noqa: E402
from metapool.platform.process import ProcessCancelled  # noqa: E402
from metapool.results import greedy_native as gn  # noqa: E402
from metapool.results.greedy_levels import LEVELS_BUILDS, SHARED_TABLE_BUILDS  # noqa: E402
from metapool.results.greedy_replay import GreedyLimits, GreedyReplayError  # noqa: E402
from metapool.results.packed_reference import PACKED_RESIDUE_BUILDS  # noqa: E402

PROFILE = KaijuProfile(mode="greedy", min_length=12, min_score=70, seg_filter=False)


class Reference:
    sha256 = "a" * 64

    def __init__(self):
        self.verified = 0

    def verify(self, check=None):
        self.verified += 1


class Runner:
    """Stands in for the job's process runner: records the command, then does what `act` says."""

    def __init__(self, act):
        self.act, self.commands = act, []

    def run(self, argv, *, cwd, stdout, stderr, timeout=None, group_memory=False):
        self.commands.append(list(argv))
        Path(stdout).write_text("P\t3\t1\t100\n")
        Path(stderr).write_text("")
        self.act(argv, Path(stderr))


def option(argv, name):
    return argv[argv.index(name) + 1]


def chunk_input(first, count, *, shift=0):
    return "".join(f"O\t{k}\tmp{first + k - 1 + shift:012d}\t250\nT\tmp{first + k - 1 + shift:012d}\t0\n"
                   for k in range(1, count + 1))


class NativePrepareTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.folder = Path(self.temporary.name).resolve()
        self.preparation = self.folder / "preparation.tsv"
        self.preparation.write_text("U\tmp000000000041\t0\n")
        self.output = self.folder / "levels-input.tsv"
        self.reference = Reference()

    def tearDown(self):
        self.temporary.cleanup()

    def call(self, runner, count=3):
        return gn.native_prepare("/t/bin/mpgreedy", runner, self.preparation, 41, count, self.output, PROFILE,
                                 self.reference, shared_tables=True)

    def left(self):
        return sorted(path.name for path in self.folder.iterdir())

    def test_the_tool_writes_the_input_and_it_is_pinned_with_the_job_s_objects(self):
        def act(argv, stderr):
            Path(option(argv, "--output")).write_text(chunk_input(41, 3))
        runner = Runner(act)
        pinned = self.call(runner)
        argv = runner.commands[0]
        self.assertEqual(argv[:2], ["/t/bin/mpgreedy", "prepare"])
        limits = GreedyLimits()
        self.assertEqual({name: option(argv, name) for name in argv[2::2]}, {
            "--input": str(self.preparation), "--output": str(self.output), "--first": "41", "--count": "3",
            "--min-length": "12", "--min-score": "70", "--seg": "0", "--score-sets": "1",
            "--max-fragment-residues": str(limits.max_fragment_residues),
            "--max-line-bytes": str(limits.max_line_bytes), "--max-objects": str(limits.max_objects)})
        self.assertIsInstance(pinned, gn.NativeInput)
        self.assertEqual((pinned.path, pinned.objects, pinned.profile, pinned.limits, pinned.reference_sha256),
                         (self.output, 3, PROFILE, limits, Reference.sha256))
        pinned.verify(self.reference)  # the hash taken is the file's
        self.assertEqual([object_id for _, object_id, _ in pinned.object_list()],
                         ["mp000000000041", "mp000000000042", "mp000000000043"])
        self.assertGreaterEqual(self.reference.verified, 2)  # before and after, as prepare_greedy
        # the tool's two logs go with the call; the preparation is the job's to drop
        self.assertEqual(self.left(), ["levels-input.tsv", "preparation.tsv"])
        self.output.write_text(chunk_input(41, 3).replace("250", "2500"))
        with self.assertRaises(GreedyReplayError):
            pinned.verify(self.reference)

    def test_a_refusal_hands_the_chunk_back_with_the_tool_s_reason_and_leaves_nothing(self):
        def act(argv, stderr):
            Path(option(argv, "--output")).write_text("half")
            stderr.write_text("mpgreedy: preparation.tsv:7: Invalid native query length\n")
            raise subprocess.CalledProcessError(1, argv)
        with self.assertRaises(gn.NativePrepareRefused) as caught:
            self.call(Runner(act))
        self.assertIn("Invalid native query length", str(caught.exception))
        self.assertIsInstance(caught.exception, GreedyReplayError)
        self.assertEqual(self.left(), ["preparation.tsv"])

    def test_a_stop_or_the_memory_limit_is_not_a_refusal(self):
        def act(argv, stderr):
            Path(option(argv, "--output")).write_text("half")
            raise ProcessCancelled("stopped")
        with self.assertRaises(ProcessCancelled):
            self.call(Runner(act))
        self.assertEqual(self.left(), ["preparation.tsv"])

    def test_an_input_naming_other_objects_is_an_error_not_a_refusal(self):
        for written in (chunk_input(41, 2), chunk_input(41, 3, shift=1), chunk_input(41, 3).replace("O\t2", "O\t5")):
            self.output.unlink(missing_ok=True)

            def act(argv, stderr, written=written):
                Path(option(argv, "--output")).write_text(written)
            with self.assertRaises(GreedyReplayError) as caught:
                self.call(Runner(act))
            self.assertNotIsInstance(caught.exception, gn.NativePrepareRefused)
            self.assertEqual(self.left(), ["preparation.tsv"])

    def test_bounds_and_profile_are_checked_before_the_tool_runs(self):
        runner = Runner(lambda argv, stderr: None)
        with self.assertRaises(GreedyReplayError):
            self.call(runner, count=0)
        with self.assertRaises(GreedyReplayError):
            self.call(runner, count=GreedyLimits().max_objects + 1)
        with self.assertRaises(GreedyReplayError):
            gn.native_prepare("t", runner, self.preparation, 1, 1, self.output, KaijuProfile(mode="mem"),
                              self.reference, shared_tables=False)
        self.assertEqual(runner.commands, [])

    def test_what_the_python_refuses_before_a_row_stays_the_python_s(self):
        runner = Runner(lambda argv, stderr: None)
        size = self.preparation.stat().st_size
        compressed = self.folder / "preparation.tsv.gz"
        compressed.write_text("U\tmp000000000041\t0\n")
        quota = GreedyLimits().max_state_bytes
        cases = [((compressed, GreedyLimits(), gn.STATE_SHARE), "compressed"),
                 ((self.preparation, GreedyLimits(max_line_bytes=sys.maxsize), gn.STATE_SHARE), "line bound"),
                 ((self.preparation, GreedyLimits(max_state_bytes=1), gn.STATE_SHARE), "a quota of 1 byte"),
                 ((self.preparation, GreedyLimits(max_state_bytes=quota - 1), gn.STATE_SHARE), "any lower quota"),
                 ((self.preparation, GreedyLimits(), quota // size + 1), "over the share of the quota")]
        for (preparation, limits, share), reason in cases:
            with self.subTest(reason), mock.patch.object(gn, "STATE_SHARE", share), \
                    self.assertRaises(gn.NativePrepareRefused):
                gn.native_prepare("/t/bin/mpgreedy", runner, preparation, 41, 3, self.output, PROFILE,
                                  self.reference, shared_tables=True, limits=limits)
        self.assertEqual(runner.commands, [])
        # at exactly the share of the default quota, or under a larger quota, the tool still takes it
        for limits, share in ((GreedyLimits(), quota // size), (GreedyLimits(max_state_bytes=2 * quota), gn.STATE_SHARE)):
            self.output.unlink(missing_ok=True)
            runner = Runner(lambda argv, stderr: Path(option(argv, "--output")).write_text(chunk_input(41, 3)))
            with mock.patch.object(gn, "STATE_SHARE", share):
                gn.native_prepare("/t/bin/mpgreedy", runner, self.preparation, 41, 3, self.output, PROFILE,
                                  self.reference, shared_tables=True, limits=limits)
            self.assertEqual(len(runner.commands), 1)

    def test_a_killed_tool_is_an_error_not_a_refusal(self):
        for code in (-9, 2):
            def act(argv, stderr, code=code):
                Path(option(argv, "--output")).write_text("half")
                raise subprocess.CalledProcessError(code, argv)
            with self.subTest(code), self.assertRaises(GreedyReplayError) as caught:
                self.call(Runner(act))
            self.assertNotIsInstance(caught.exception, gn.NativePrepareRefused)
            self.assertEqual(self.left(), ["preparation.tsv"])

    def test_an_existing_input_or_log_is_never_removed(self):
        for name in ("levels-input.tsv", gn.PREPARE_LOGS[1]):
            kept = self.folder / name
            kept.write_text("KEEP\n")
            runner = Runner(lambda argv, stderr: None)
            with self.subTest(name), self.assertRaises(FileExistsError):
                self.call(runner)
            self.assertEqual((kept.read_text(), runner.commands), ("KEEP\n", []))
            kept.unlink()

    def test_relative_paths_are_the_caller_s(self):
        def act(argv, stderr):
            self.assertTrue(Path(option(argv, "--input")).is_absolute())
            self.assertTrue(Path(option(argv, "--output")).is_absolute())
            Path(option(argv, "--output")).write_text(chunk_input(41, 3))
        before = Path.cwd()
        os.chdir(self.folder.parent)
        try:
            pinned = gn.native_prepare("/t/bin/mpgreedy", Runner(act), Path(self.folder.name) / "preparation.tsv", 41, 3,
                                       Path(self.folder.name) / "levels-input.tsv", PROFILE, self.reference,
                                       shared_tables=True)
        finally:
            os.chdir(before)
        self.assertEqual(pinned.path, self.output.resolve())

    def test_a_preparation_changed_while_the_tool_ran_is_refused(self):
        def act(argv, stderr):
            Path(option(argv, "--output")).write_text(chunk_input(41, 3))
            self.preparation.write_text("U\tmp000000000041\t1\n")  # same size
        with self.assertRaises(GreedyReplayError) as caught:
            self.call(Runner(act))
        self.assertIn("changed during validation", str(caught.exception))
        self.assertEqual(self.left(), ["preparation.tsv"])


class NativePrepareBuildTests(unittest.TestCase):
    def test_only_v9_and_later_carry_the_command(self):
        for name in ("mpgreedy-v9-linux-ubuntu24-v1", "mpgreedy-v10-linux-ubuntu24-v1", "mpgreedy-v11-linux-ubuntu24-v1",
                     "mpgreedy-v12-linux-ubuntu24-v1", "mpgreedy-v12-linux-ubuntu24-v2"):
            self.assertTrue(gn.prepare_supported(SimpleNamespace(root=Path("/t") / name)))
        for name in ("mpgreedy-v8-linux-ubuntu24-v1", "mpgreedy-v7-linux-ubuntu24-v1", "mpmem-v5-linux-ubuntu24-v1"):
            self.assertFalse(gn.prepare_supported(SimpleNamespace(root=Path("/t") / name)))
        self.assertFalse(gn.prepare_supported(None))

    def test_the_build_made_now_is_v12_and_it_keeps_everything_v9_could(self):
        import build_linux_bundle
        import build_mpmem
        import build_windows_portable
        built = build_mpmem.TOOLS["mpgreedy"][3]
        self.assertEqual(built, "mpgreedy-v12-linux-ubuntu24-v2")
        for builds in (gn.NATIVE_PREPARE_BUILDS, LEVELS_BUILDS, SHARED_TABLE_BUILDS, PACKED_RESIDUE_BUILDS):
            self.assertIn(built, builds)
            for earlier in ("mpgreedy-v9-linux-ubuntu24-v1", "mpgreedy-v10-linux-ubuntu24-v1",
                            "mpgreedy-v11-linux-ubuntu24-v1", "mpgreedy-v12-linux-ubuntu24-v1"):
                self.assertIn(earlier, builds)  # jobs started with them resume with them
        self.assertEqual(Path(build_linux_bundle.TOOLS["mpgreedy"][0]).name, built)
        for tool in ("mpgreedy", "mpmem", "mpfmi", "mppack"):
            self.assertEqual(Path(build_linux_bundle.TOOLS[tool][0]).name, build_mpmem.TOOLS[tool][3])
        archive = build_linux_bundle.ARCHIVE
        self.assertEqual(archive, "metapool-linux-packages-v21.tar")
        payload = build_windows_portable.INSTALLER_PAYLOAD["vendor/metapool-linux-packages-v21"]
        self.assertEqual(payload, ("linux-packages-lock.json", archive))
        import build_linux_release
        self.assertEqual(build_linux_release.PACKAGES.name + ".tar", archive)
        # what MetaGenus looks for is what the release brings
        from metapool.genus.tools import PACKAGES
        self.assertEqual({name: build_linux_bundle.TOOLS[name] for name in PACKAGES},
                         {name: ("tools/" + folder, manifest, kind) for name, (folder, manifest, kind) in PACKAGES.items()})
        # and so is what the trimming looks for
        import build_fastp
        from metapool.trim import cli as trim
        self.assertEqual(build_linux_bundle.TOOLS["fastp"], ("tools/fastp/" + trim.FASTP_BUILD, "tools.json", build_fastp.KIND))
        self.assertEqual((build_fastp.DEFAULT_ID, trim.TOOLS.as_posix()), (trim.FASTP_BUILD, ".local/share/metapool/tools/fastp"))

    def test_the_mpmem_made_now_takes_the_single_pass_and_13_bit_residues(self):
        import build_mpmem
        from metapool.runtime.mem_v2_jobs import SINGLE_PASS_BUILDS
        built = build_mpmem.TOOLS["mpmem"][3]
        self.assertEqual(built, "mpmem-v7-linux-ubuntu24-v2")
        for name in ("mpmem-v5-linux-ubuntu24-v1", "mpmem-v6-linux-ubuntu24-v1", "mpmem-v7-linux-ubuntu24-v1", built):
            self.assertIn(name, SINGLE_PASS_BUILDS)
            self.assertIn(name, PACKED_RESIDUE_BUILDS)


if __name__ == "__main__":
    unittest.main()
