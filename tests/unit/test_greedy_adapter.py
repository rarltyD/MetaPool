"""Pin/CLI boundaries specific to the native Greedy observation engine."""
import json
import os
from pathlib import Path
import tempfile
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from metapool.core.models import KaijuProfile
from metapool.engines.kaiju.adapter import KaijuAdapter
from metapool.engines.kaiju.registry import EngineError, EngineRegistry, sha256_file


class CapturingRunner:
    def __init__(self, *, preparation=True, protocol="kaiju-greedy-frontier-v3"):
        self.preparation, self.protocol, self.commands = preparation, protocol, []

    def capture(self, argv, *, cwd):
        if argv[-1] == "--protocol":
            return SimpleNamespace(returncode=0, stdout=self.protocol + "\n", stderr="")
        help_text = "Kaiju 1.10.3\n-a STRING -m INT -s INT -E FLOAT -j FILENAME -v\n"
        if self.preparation:
            help_text += "   -P Greedy raw preparation\n"
        return SimpleNamespace(returncode=1, stdout=help_text, stderr="")

    def run(self, argv, **kwargs):
        self.commands.append(argv)
        output = Path(argv[argv.index("-o") + 1] if "-o" in argv else argv[-1])
        output.write_text("U\tx\t0\n", encoding="ascii")


class GreedyAdapterTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.package = self.root / "pinned"
        self.package.mkdir()
        self.manifest = dict(schema_version=1, engine_name="kaiju", build_id="pinned", upstream_version="1.10.3",
                             upstream_commit="a36cd21d1c04d17a4f7e3744c17e8e8508e69e3b", build_kind="patched",
                             patchset="global-search-greedy-frontier-v3", platform="windows-native" if os.name == "nt" else "linux",
                             adapter_protocol="kaiju-dna-v1", index_format="kaiju-native-LP64-le-v1.10.3", executables={})
        for role in ("kaiju", "frontier"):
            path = self.package / role
            path.write_bytes(role.encode("ascii"))
            self.manifest["executables"][role] = dict(path=role, sha256=sha256_file(path))
        for name in ("index.fmi", "nodes.dmp", "reads1.fna", "reads2.fna", "requests.tsv"):
            (self.root / name).write_bytes(b"test input")

    def adapter(self, runner=None):
        (self.package / "engine.json").write_text(json.dumps(self.manifest), encoding="utf-8")
        return KaijuAdapter(EngineRegistry(self.root).pin("pinned"), runner or CapturingRunner())

    def preparation_args(self):
        return dict(index=self.root / "index.fmi", nodes=self.root / "nodes.dmp", reads=self.root / "reads1.fna",
                    reads2=self.root / "reads2.fna", output=self.root / "prepared.tsv", log_prefix=self.root / "prepare",
                    profile=KaijuProfile(mode="greedy", min_length=12, min_score=70, mismatches=2, max_evalue=0.02, threads=2))

    def test_normal_upstream_and_other_commit_cannot_replace_frontier(self):
        self.manifest.update(build_kind="upstream", patchset=None)
        with self.assertRaisesRegex(EngineError, "patchset"):
            self.adapter().inspect_engine(required_greedy_frontier=True)
        self.manifest.update(build_kind="patched", patchset="global-search-greedy-frontier-v3", upstream_commit="f" * 40)
        with self.assertRaisesRegex(EngineError, "audited"):
            self.adapter().inspect_engine(required_greedy_frontier=True)

    def test_v3_to_v7_transports(self):
        """The builds list and run sessions with the v3 ready line; v4 to v7 take threads,
        since v5 they read the next part ahead, since v6 the part's index in place."""
        from metapool.engines.kaiju.adapter import SESSION_READY_LINES
        for version in (3, 4, 5, 6, 7):
            with self.subTest(version=version):
                patchset = f"global-search-greedy-frontier-v{version}"
                self.manifest["patchset"] = patchset
                adapter = self.adapter(CapturingRunner(protocol=f"kaiju-greedy-frontier-v{version}"))
                adapter.inspect_engine(required_greedy_frontier=True)
                self.assertTrue(adapter.frontier_sessions)
                self.assertTrue(adapter.frontier_listing)
                self.assertEqual(adapter.frontier_threads, version >= 4)
                self.assertEqual(adapter.frontier_prefetch, version >= 5)
                self.assertEqual(adapter.index_in_place, version >= 6)
                self.assertEqual(SESSION_READY_LINES[patchset], b"R\tkaiju-greedy-frontier-v3-session\n")

    def test_a_v4_pin_refuses_a_v3_worker_and_back(self):
        for patchset, protocol in (("global-search-greedy-frontier-v4", "kaiju-greedy-frontier-v3"),
                                   ("global-search-greedy-frontier-v3", "kaiju-greedy-frontier-v4"),
                                   ("global-search-greedy-frontier-v5", "kaiju-greedy-frontier-v4"),
                                   ("global-search-greedy-frontier-v4", "kaiju-greedy-frontier-v5"),
                                   ("global-search-greedy-frontier-v6", "kaiju-greedy-frontier-v5"),
                                   ("global-search-greedy-frontier-v5", "kaiju-greedy-frontier-v6"),
                                   ("global-search-greedy-frontier-v7", "kaiju-greedy-frontier-v6"),
                                   ("global-search-greedy-frontier-v6", "kaiju-greedy-frontier-v7")):
            with self.subTest(patchset=patchset):
                self.manifest["patchset"] = patchset
                with self.assertRaisesRegex(EngineError, "protocol"):
                    self.adapter(CapturingRunner(protocol=protocol)).inspect_engine(required_greedy_frontier=True)

    def test_native_preparation_and_protocol_are_observed(self):
        for runner, expected in ((CapturingRunner(preparation=False), "preparation"),
                                 (CapturingRunner(protocol="kaiju-greedy-frontier-v99"), "protocol")):
            with self.assertRaisesRegex(EngineError, expected):
                self.adapter(runner).inspect_engine(required_greedy_frontier=True)

    def test_paired_preparation_keeps_selected_controls(self):
        runner = CapturingRunner()
        self.adapter(runner).run_greedy_preparation(**self.preparation_args())
        command = runner.commands[0]
        self.assertIn("-P", command)
        self.assertIn("-x", command)
        self.assertIn("-j", command)
        for flag, expected in (("-m", "12"), ("-s", "70"), ("-e", "2"), ("-E", "0.02"), ("-z", "2")):
            self.assertEqual(command[command.index(flag) + 1], expected)
        with self.assertRaisesRegex(EngineError, "already exists"):
            self.adapter(runner).run_greedy_preparation(**self.preparation_args())
        self.assertEqual(len(runner.commands), 1)

    def test_frontier_response_may_not_be_implicitly_overwritten(self):
        runner = CapturingRunner()
        adapter = self.adapter(runner)
        args = dict(index=self.root / "index.fmi", requests=self.root / "requests.tsv",
                    response=self.root / "response.tsv", log_prefix=self.root / "frontier")
        adapter.run_frontier(**args)
        with self.assertRaisesRegex(EngineError, "already exists"):
            adapter.run_frontier(**args)
        self.assertEqual(len(runner.commands), 1)


if __name__ == "__main__":
    unittest.main()
