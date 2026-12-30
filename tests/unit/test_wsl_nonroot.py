"""Account isolation and immutable install checks; fake workers do not certify Kaiju."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from metapool.engines.kaiju.registry import EngineRegistry, sha256_file
from metapool.platform.wsl_client import COMMIT, WslClientError, WslJobController, load_worker_config
from metapool.runtime.store import atomic_json
from metapool.runtime.wsl_worker import (RuntimePin, WorkerError, WorkerService, linux_identity,
    reject_path_symlinks, system_fingerprint, validate_linux_user, validate_runtime_location)

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
try:
    spec = importlib.util.spec_from_file_location("install_worker_nonroot_tests", ROOT / "scripts/install_wsl_worker.py")
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
finally:
    sys.path.pop(0)

IDENTITY = {"username": "metapool", "uid": 1000, "home": "/home/metapool"}


def config():
    root = "/home/metapool/metapool-wsl-runtime-v6"
    return {"schema_version": 1, "distribution": "Selected distro", "user": "metapool",
            "identity": dict(IDENTITY), "linux_root": root, "python": root + "/runtime/python/launch-python",
            "worker_module": "metapool.runtime.wsl_worker", "runtime_id": "runtime-v6",
            "runtime_fingerprint": "1" * 64, "worker_manifest_sha256": "2" * 64}


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def load(self, value):
        target = self.root / "config.json"
        atomic_json(target, value)
        return load_worker_config(target)

    def test_normal_account_and_legacy_root_are_supported(self):
        self.assertEqual(self.load(config())["identity"], IDENTITY)
        old = config()
        old.pop("identity")
        old.update(user="root", linux_root="/root/metapool-wsl-runtime-v5", python="/usr/bin/python3")
        self.assertEqual(self.load(old), old)

    def test_nonroot_cannot_use_a_legacy_unpinned_identity(self):
        value = config()
        value.pop("identity")
        with self.assertRaisesRegex(WslClientError, "pinned Linux identity"):
            self.load(value)

    def test_hostile_or_ambiguous_usernames_are_rejected(self):
        for user in ("--root", "meta pool", "root;id", "root\n", "Metapool", "a" * 33, "$(id)", "../root", "a:b"):
            with self.subTest(user=user), self.assertRaises((WorkerError, WslClientError)):
                validate_linux_user(user)
            with self.subTest(config_user=user), self.assertRaises(WslClientError):
                self.load(dict(config(), user=user))

    def test_root_home_zero_uid_boolean_uid_and_other_name_are_rejected(self):
        for changed in ({"home": "/root"}, {"home": "/mnt/c/home"}, {"uid": 0}, {"uid": True},
                        {"uid": -1}, {"uid": 2147483648}, {"username": "another"}):
            value = config()
            value["identity"].update(changed)
            with self.subTest(changed=changed), self.assertRaises(WslClientError):
                self.load(value)

    def test_new_runtime_and_python_cannot_escape_selected_home(self):
        for root in ("/root/metapool-wsl-runtime-v6", "/home/other/metapool-wsl-runtime-v6",
                     "/home/metapool/sub/metapool-wsl-runtime-v6", "/home/metapool/../other/metapool-wsl-runtime-v6"):
            with self.subTest(root=root), self.assertRaises(WslClientError):
                self.load(dict(config(), linux_root=root))
        with self.assertRaisesRegex(WslClientError, "bundled Python"):
            self.load(dict(config(), python="/usr/bin/python3"))

    def connect(self, value, identity, uid):
        atomic_json(self.root / "wsl-worker.json", value)
        hello = {"protocol_version": 1, "runtime_id": value["runtime_id"], "fingerprint": value["runtime_fingerprint"],
                 "upstream_commit": COMMIT, "worker_manifest_sha256": value["worker_manifest_sha256"],
                 "distribution": value["distribution"], "linux_root": value["linux_root"], "user": uid}
        if identity is not None:
            hello["identity"] = identity
        transport = SimpleNamespace(error=None, stderr_tail=b"", request=MagicMock(return_value=hello), close=MagicMock())
        client = WslJobController(self.root, transport_factory=lambda *a, **k: transport)
        with patch.object(client, "_prefix", return_value=["wsl.exe", "--user", value["user"]]):
            result = client.connect()
        transport.request.assert_called_once_with("hello", {}, timeout=60)
        return result

    def test_worker_launch_explicitly_selects_the_configured_account(self):
        atomic_json(self.root / "wsl-worker.json", config())
        client = WslJobController(self.root)
        with patch("metapool.platform.wsl_client.shutil.which", return_value="wsl.exe"):
            self.assertEqual(client._prefix(), ["wsl.exe", "--distribution", "Selected distro", "--user", "metapool", "--exec"])

    def test_actual_hello_must_match_username_uid_and_home_before_other_rpc(self):
        self.assertEqual(self.connect(config(), dict(IDENTITY), 1000)["identity"], IDENTITY)
        for changed in ({"username": "root"}, {"uid": 0}, {"home": "/root"}, {"uid": True}):
            with self.subTest(changed=changed), self.assertRaisesRegex(WslClientError, "Linux username"):
                self.connect(config(), dict(IDENTITY, **changed), 1000)
        for identity, uid in ((None, 1000), (IDENTITY, 0), (IDENTITY, True)):
            with self.subTest(uid=uid), self.assertRaises(WslClientError):
                self.connect(config(), identity, uid)

    def test_legacy_root_hello_still_requires_real_integer_zero_uid(self):
        value = config()
        value.pop("identity")
        value.update(user="root", linux_root="/root/metapool-wsl-runtime-v5", python="/usr/bin/python3")
        self.assertEqual(self.connect(value, None, 0)["user"], 0)
        for uid in (False, 1000, None):
            with self.subTest(uid=uid), self.assertRaises(WslClientError):
                self.connect(value, None, uid)


class InstallIdentityTests(unittest.TestCase):
    def identity(self, *, username="metapool", uid=1000, home="/home/metapool", euid=1000):
        account = SimpleNamespace(pw_name=username, pw_uid=uid, pw_dir=home)
        with patch("metapool.runtime.wsl_worker.sys.platform", "linux"), \
                patch.dict(sys.modules, {"pwd": SimpleNamespace(getpwuid=lambda value: account)}), \
                patch.object(os, "getuid", return_value=uid, create=True), \
                patch.object(os, "geteuid", return_value=euid, create=True), \
                patch.dict(os.environ, {"HOME": "/root", "USER": "root"}):
            return linux_identity()

    def test_actual_identity_uses_passwd_ignoring_inherited_root_environment(self):
        self.assertEqual(self.identity(), IDENTITY)

    def test_identity_rejects_root_home_and_effective_uid_mismatch(self):
        for args in ({"home": "/root"}, {"uid": 0, "euid": 0}, {"username": "root"}, {"euid": 0}):
            with self.subTest(args=args), self.assertRaises(WorkerError):
                self.identity(**args)

    def test_installer_never_falls_back_to_root_or_another_account(self):
        with patch.object(installer, "linux_identity", return_value={"username": "root", "uid": 0, "home": "/root"}):
            with self.assertRaisesRegex(ValueError, "explicitly requested"):
                installer.installation_identity("metapool")
        with patch.object(installer, "linux_identity", return_value=IDENTITY):
            self.assertEqual(installer.installation_identity("metapool"), IDENTITY)

    def test_runtime_destination_refuses_aliases_traversal_and_other_homes(self):
        valid = "/home/metapool/metapool-wsl-runtime-v6"
        self.assertEqual(validate_runtime_location(valid, IDENTITY).name, "metapool-wsl-runtime-v6")
        for target in (valid + "/", valid.replace("/home/", "//home/"), valid.replace("/home/", "/home/./"),
                       "/root/metapool-wsl-runtime-v6", "/home/metapool/../root/metapool-wsl-runtime-v6",
                       "/home/metapool/new-worker", "/home/metapool/sub/metapool-wsl-runtime-v6"):
            with self.subTest(target=target), self.assertRaises(WorkerError):
                validate_runtime_location(target, IDENTITY)

    def test_symlinked_home_or_version_is_refused_even_for_an_internal_alias(self):
        for link in ("metapool", "metapool-wsl-runtime-v6"):
            with patch.object(Path, "is_symlink", lambda candidate: candidate.name == link):
                with self.subTest(link=link), self.assertRaisesRegex(WorkerError, "symbolic link"):
                    reject_path_symlinks(Path("/home/metapool/metapool-wsl-runtime-v6"))

    def test_nonroot_engine_directory_cannot_be_shared_root_or_a_symlink(self):
        for engines in ("/root/metapool-workspace-v1/engines/kaiju", "/home/other/engines",
                        "/home/metapool/../root/engines", "/home/metapool//engines"):
            with self.subTest(engines=engines), self.assertRaises(ValueError):
                installer.installation_engines(engines, IDENTITY)
        with patch.object(Path, "is_symlink", lambda candidate: candidate.name == "kaiju"):
            with self.assertRaisesRegex(WorkerError, "symbolic link"):
                installer.installation_engines("/home/metapool/.local/share/metapool/engines/kaiju", IDENTITY)

    def test_existing_version_is_never_replaced_and_home_owner_is_checked(self):
        target = MagicMock()
        target.parent.is_dir.return_value = True
        target.parent.stat.return_value = SimpleNamespace(st_uid=1000)
        target.exists.return_value = True
        with patch.object(installer, "validate_runtime_location", return_value=target), \
                patch.object(installer, "reject_path_symlinks"), patch.object(os, "access", return_value=True):
            with self.assertRaises(FileExistsError):
                installer.installation_destination("unused", IDENTITY)
            target.parent.stat.return_value = SimpleNamespace(st_uid=0)
            with self.assertRaisesRegex(ValueError, "belong"):
                installer.installation_destination("unused", IDENTITY)
        target.mkdir.assert_not_called()


class RuntimeIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.runtime = self.root / "metapool-wsl-runtime-v6"
        self.runtime.mkdir()
        package = self.root / "engines/test"
        package.mkdir(parents=True)
        (package / "kaiju").write_bytes(b"fake identity only")
        atomic_json(package / "engine.json", {"schema_version": 1, "engine_name": "kaiju", "build_id": "test",
            "upstream_version": "1.10.3", "upstream_commit": COMMIT, "build_kind": "upstream", "patchset": None,
            "platform": "linux", "adapter_protocol": "kaiju-dna-v1", "index_format": "fake",
            "executables": {"kaiju": {"path": "kaiju", "sha256": sha256_file(package / "kaiju")}}})
        engine = EngineRegistry(self.root / "engines").pin("test")
        self.manifest = {"schema_version": 1, "protocol_version": 1, "runtime_id": "runtime-v6",
            "distribution": "Selected distro", "identity": dict(IDENTITY), "system": dict(system_fingerprint(), uid=1000),
            "engines_root": str(self.root / "engines"), "files_sha256": {},
            "engine_pins": {"test": {"manifest_sha256": engine.manifest_hash, "artifacts": dict(engine.hashes)}}}
        atomic_json(self.runtime / "worker-manifest.json", self.manifest)
        self.hash = sha256_file(self.runtime / "worker-manifest.json")

    def tearDown(self):
        self.temp.cleanup()

    def pin(self, identity=IDENTITY):
        with patch("metapool.runtime.wsl_worker.linux_identity", return_value=identity), \
                patch("metapool.runtime.wsl_worker.system_fingerprint", return_value=self.manifest["system"]), \
                patch("metapool.runtime.wsl_worker.validate_runtime_location", return_value=self.runtime):
            return RuntimePin(self.runtime, self.hash)

    def test_actual_account_change_blocks_runtime_despite_matching_binary_hashes(self):
        self.pin()
        for changed in ({"username": "root"}, {"uid": 0}, {"home": "/root"}):
            with self.subTest(changed=changed), self.assertRaisesRegex(WorkerError, "identity changed"):
                self.pin(dict(IDENTITY, **changed))

    def test_a_new_wsl_kernel_keeps_the_runtime_other_changes_do_not(self):
        # Windows updates the WSL kernel by itself; the pinned Python and system stay strict.
        def pin_with(system):
            with patch("metapool.runtime.wsl_worker.linux_identity", return_value=IDENTITY), \
                    patch("metapool.runtime.wsl_worker.system_fingerprint", return_value=system), \
                    patch("metapool.runtime.wsl_worker.validate_runtime_location", return_value=self.runtime):
                return RuntimePin(self.runtime, self.hash)
        newer = dict(self.manifest["system"], kernel="9.9.9-microsoft-standard-WSL2")
        self.assertEqual(pin_with(newer).kernel, "9.9.9-microsoft-standard-WSL2")
        for changed in ({"python_sha256": "0" * 64}, {"os_release_sha256": "1" * 64}, {"sqlite_version": "0"}):
            with self.subTest(changed=changed), self.assertRaisesRegex(WorkerError, "environment changed"):
                pin_with(dict(newer, **changed))

    def test_new_hello_publishes_actual_identity_and_keeps_numeric_legacy_user(self):
        service = WorkerService.__new__(WorkerService)
        service.root = self.runtime
        data = dict(self.manifest, system={"uid": 1000})
        service.runtime = SimpleNamespace(data=data, fingerprint="1" * 64, manifest_hash=self.hash)
        with patch("metapool.runtime.wsl_worker.linux_identity", return_value=IDENTITY):
            hello = service.hello()
        self.assertEqual(hello["user"], 1000)
        self.assertEqual(hello["identity"], IDENTITY)
        self.assertFalse(hello["development_root_user"])
        self.assertFalse(hello["production_greedy_parts"])

    def test_symlink_swap_to_same_pinned_manifest_is_refused(self):
        with patch.object(Path, "is_symlink", lambda candidate: candidate.name == "worker-manifest.json"):
            with self.assertRaisesRegex(WorkerError, "symbolic link"):
                self.pin()


if __name__ == "__main__":
    unittest.main()
