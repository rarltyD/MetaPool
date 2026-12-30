"""Mode and capability boundaries; no fake test certifies search equivalence."""
from dataclasses import asdict
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from metapool.core.models import KaijuProfile
from metapool.engines.kaiju.registry import EngineError
from metapool.gui.app import MetaPoolApp, MODE_LABELS
from metapool.platform.wsl_client import WslClientError, WslJobController
from metapool.runtime.jobs import JobSpec
from metapool.runtime.wsl_worker import COMMIT, WorkerError, WorkerService

FRONTIER = "1.10.3-greedy-frontier-v3-linux-ubuntu24-v1"
TITLE = "Greedy: все части (проверяемый frontier)"


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.config = {"schema_version": 1, "distribution": "Test distro", "user": "root",
                       "linux_root": "/root/test-runtime", "python": "/usr/bin/python3",
                       "worker_module": "metapool.runtime.wsl_worker", "runtime_id": "test-runtime",
                       "runtime_fingerprint": "1" * 64, "worker_manifest_sha256": "2" * 64}
        (self.root / "wsl-worker.json").write_text(json.dumps(self.config), encoding="utf-8")
        self.client = WslJobController(self.root)
        self.client._transport = SimpleNamespace(error=None)
        self.client._hello = {"capabilities": [], "greedy_replay_build_id": None}
        self.client.catalog_cache = {"engines": {FRONTIER: {}},
                                     "databases": {"/root/test-runtime/databases/test": {"db_id": "test"}}}
        self.spec = JobSpec(FRONTIER, "/root/test-runtime/databases/test", self.root / "reads.fna",
                            profile=KaijuProfile(mode="greedy"), mode="greedy_replay")

    def tearDown(self):
        self.temporary.cleanup()

    def test_old_runtime_rejects_greedy_before_mapping_or_create(self):
        with patch.object(self.client, "_input_pin", side_effect=AssertionError("No source import")), \
                patch.object(self.client, "_rpc", side_effect=AssertionError("No mutating RPC")):
            with self.assertRaisesRegex(WslClientError, "greedy_replay_v1"):
                self.client.create(self.spec)
        self.assertFalse(self.client.supports_greedy_replay)

    def test_new_runtime_keeps_greedy_mode_and_profile_without_substitution(self):
        self.client._hello = {"capabilities": ["greedy_replay_v1"], "greedy_replay_build_id": FRONTIER}
        with patch.object(self.client, "_input_pin", return_value={"sha256": "3" * 64}) as importer:
            payload = self.client._spec(self.spec)
        self.assertTrue(self.client.supports_greedy_replay)
        self.assertEqual(payload["mode"], "greedy_replay")
        self.assertEqual(payload["engine_build_id"], FRONTIER)
        self.assertEqual(payload["profile"], asdict(self.spec.profile))
        self.assertEqual(importer.call_count, 1)

    def test_ordinary_build_cannot_replace_patched_frontier(self):
        self.client._hello = {"capabilities": ["greedy_replay_v1"], "greedy_replay_build_id": FRONTIER}
        spec = JobSpec("ordinary", self.spec.database_root, self.spec.input1,
                       profile=self.spec.profile, mode="greedy_replay")
        with patch.object(self.client, "_input_pin", side_effect=AssertionError("No source import")):
            with self.assertRaisesRegex(WslClientError, "no ordinary substitution"):
                self.client._spec(spec)
        with patch.object(self.client, "_rpc", side_effect=AssertionError("No inspect RPC")):
            with self.assertRaisesRegex(WslClientError, "Greedy search profile"):
                self.client.inspect_build(FRONTIER, "greedy_replay", "mem")

    def test_advertised_capability_without_pinned_build_is_refused_at_connect(self):
        hello = {"protocol_version": 1, "runtime_id": self.config["runtime_id"], "fingerprint": "1" * 64,
                 "upstream_commit": COMMIT, "worker_manifest_sha256": "2" * 64, "distribution": "Test distro",
                 "linux_root": "/root/test-runtime", "user": 0, "capabilities": ["greedy_replay_v1"],
                 "greedy_replay_build_id": FRONTIER, "engine_build_ids": ["ordinary"]}
        transport = SimpleNamespace(error=None, stderr_tail=b"", close=MagicMock(),
                                     request=lambda *args, **kwargs: hello)
        client = WslJobController(self.root, transport_factory=lambda *args, **kwargs: transport)
        with patch.object(client, "_prefix", return_value=["wsl.exe"]):
            with self.assertRaisesRegex(WslClientError, "capability lacks"):
                client.connect()
        self.assertIsNone(client._hello)
        transport.close.assert_called_once()

    def test_runtime_with_a_removed_greedy_build_connects_without_greedy(self):
        old = "1.10.3-greedy-frontier-v1-linux-ubuntu24-v1"  # no longer used
        hello = {"protocol_version": 1, "runtime_id": self.config["runtime_id"], "fingerprint": "1" * 64,
                 "upstream_commit": COMMIT, "worker_manifest_sha256": "2" * 64, "distribution": "Test distro",
                 "linux_root": "/root/test-runtime", "user": 0, "capabilities": ["greedy_replay_v1", "x_v1"],
                 "greedy_replay_build_id": old, "engine_build_ids": [old]}
        transport = SimpleNamespace(error=None, stderr_tail=b"", close=MagicMock(),
                                     request=lambda *args, **kwargs: hello)
        client = WslJobController(self.root, transport_factory=lambda *args, **kwargs: transport)
        with patch.object(client, "_prefix", return_value=["wsl.exe"]):
            client.connect()
        self.assertFalse(client.supports_greedy_replay)
        self.assertEqual(client._hello["capabilities"], ["x_v1"])
        transport.close.assert_not_called()


class WorkerGreedyBoundaries(unittest.TestCase):
    def service(self, *, build=FRONTIER, kind="patched", patchset="global-search-greedy-frontier-v3", mapping=True):
        engine = SimpleNamespace(build_id=build, upstream_commit=COMMIT, platform="linux",
                                 build_kind=kind, index_format="kaiju-native-LP64-le-v1.10.3",
                                 manifest_hash="a" * 64)
        def require(**requirements):
            if requirements["required_patchset"] != patchset:
                raise EngineError("Required Kaiju patchset differs")
        engine.require = MagicMock(side_effect=require)
        service = WorkerService.__new__(WorkerService)
        service.root = Path("/root/test-runtime")
        service.runtime = SimpleNamespace(data={"runtime_id": "test-runtime", "distribution": "Test distro",
            "system": {"uid": 0}, "engine_pins": {build: {}},
            "engine_builds": {"upstream": "ordinary", **({"greedy": build} if mapping else {})}},
            fingerprint="b" * 64, manifest_hash="c" * 64, verify=lambda: None)
        service._engine = lambda build_id: engine
        service._import_input = MagicMock(side_effect=AssertionError("No inputs should be imported"))
        return service, engine

    def test_capability_is_explicit_and_requires_fixed_engine_identity(self):
        service, engine = self.service()
        hello = service.hello()
        self.assertIn("greedy_replay_v1", hello["capabilities"])
        self.assertEqual(hello["greedy_replay_build_id"], FRONTIER)
        self.assertFalse(hello["production_greedy_parts"])
        engine.require.assert_called_once_with(index_format="kaiju-native-LP64-le-v1.10.3",
                                                required_patchset="global-search-greedy-frontier-v3")
        for options in ({"mapping": False}, {"build": "ordinary"}):
            with self.subTest(options=options):
                older, _ = self.service(**options)
                self.assertNotIn("greedy_replay_v1", older.hello()["capabilities"])

    def test_wrong_patchset_profile_and_build_are_rejected_before_import(self):
        raw = {"engine_build_id": FRONTIER, "database_id": "test", "input1": {},
               "profile": asdict(KaijuProfile(mode="greedy")), "mode": "greedy_replay", "memory_budget_mb": 1024}
        cases = [({"build": "ordinary"}, raw, "pinned native"),
                 ({"patchset": "different"}, raw, "patchset"),
                 ({"mapping": False}, raw, "greedy_replay_v1"),
                 ({}, dict(raw, profile=asdict(KaijuProfile(mode="mem"))), "Greedy search profile")]
        for options, payload, message in cases:
            with self.subTest(options=options), self.assertRaisesRegex((WorkerError, EngineError), message):
                service, _ = self.service(**options)
                service._spec(payload)
        service, _ = self.service()
        with patch("metapool.runtime.wsl_worker.KaijuAdapter") as adapter:
            result = service.dispatch("inspect", {"build_id": FRONTIER, "mode": "greedy_replay", "search_mode": "greedy"})
            adapter.return_value.inspect_engine.assert_called_once_with(required_mem_lengths=False,
                                                                       required_greedy_frontier=True)


class GuiGreedyBoundaries(unittest.TestCase):
    def setUp(self):
        # These checks read the Russian source labels and messages.
        from metapool.gui import i18n
        i18n.set_language("ru")

    def app(self, *, supported, build=FRONTIER, search="Greedy"):
        app = MetaPoolApp.__new__(MetaPoolApp)
        client = SimpleNamespace(supports_greedy_replay=supported)
        app.controller = app._wsl_controller = client
        app._wsl_required = True
        app.developer = True  # manual build choice; users get auto_build()
        values = {"input1": "reads.fna", "input2": "", "database": "/root/test-runtime/databases/test", "engine": build,
                  "execution": TITLE, "mode": search, "min_length": "11", "min_score": "65", "mismatches": "3",
                  "evalue": "0.01", "threads": "1", "ram_gb": "1", "seg": True}
        for key, value in values.items():
            setattr(app, key, SimpleNamespace(get=lambda value=value: value))
        return app

    def test_gui_old_runtime_and_ordinary_build_guard(self):
        self.assertEqual(MODE_LABELS["Greedy: all parts (verifiable frontier)"], "greedy_replay")
        for args, message in (({"supported": False}, "совместимую версию"),
                              ({"supported": True, "build": "ordinary"}, "Обычная сборка"),
                              ({"supported": True, "search": "MEM"}, "алгоритм Greedy")):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, message):
                self.app(**args)._spec()

    def test_gui_profile_retains_filters_and_resource_values(self):
        spec = self.app(supported=True)._spec()
        self.assertEqual(spec.mode, "greedy_replay")
        self.assertEqual(spec.engine_build_id, FRONTIER)
        self.assertEqual(spec.profile, KaijuProfile(mode="greedy", min_length=11, min_score=65,
                                                   mismatches=3, max_evalue=.01, threads=1, seg_filter=True))
        self.assertEqual(spec.memory_budget_mb, 1024)


if __name__ == "__main__":
    unittest.main()
