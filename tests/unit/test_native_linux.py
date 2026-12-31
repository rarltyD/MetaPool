"""MetaPool on a computer's own Linux: what can be checked without one. The installation itself and
the searches are checked in Linux: tests/packaging/check_linux_release.sh, tests/runtime/check_native_linux.py."""
import ast
import importlib.util
import io
import json
from pathlib import Path, PurePosixPath
import struct
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from metapool.gui import i18n  # noqa: E402
from metapool.platform import disk, native, wsl_client  # noqa: E402

HOME = "/data/my lab/metapool"
CONFIG = {"schema_version": 1, "distribution": native.NATIVE, "user": "uid1000",
          "identity": {"username": "uid1000", "uid": 1000, "home": HOME},
          "linux_root": HOME + "/metapool-wsl-runtime-v1",
          "python": HOME + "/metapool-wsl-runtime-v1/runtime/python/launch-python",
          "worker_module": "metapool.runtime.wsl_worker", "runtime_id": "metapool-wsl-" + "a" * 32,
          "runtime_fingerprint": "b" * 64, "worker_manifest_sha256": "c" * 64}


def script(name):
    spec = importlib.util.spec_from_file_location(name + "_native_test", ROOT / "scripts" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class NativeConfigurationTests(unittest.TestCase):
    def load(self, **changes):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "wsl-worker.json"
            path.write_text(json.dumps(dict(CONFIG, **changes)), encoding="utf-8")
            return wsl_client.load_worker_config(path)

    def test_a_home_on_any_disk_and_the_account_by_its_number(self):
        self.assertEqual(self.load()["linux_root"], CONFIG["linux_root"])
        root = {"username": "root", "uid": 0, "home": HOME}
        self.assertEqual(self.load(user="root", identity=root)["user"], "root")

    def test_refusals(self):
        identity = CONFIG["identity"]
        for changes in ({"user": "someone"}, {"user": "uid1001"}, {"identity": None},
                        {"identity": dict(identity, uid=0)}, {"identity": dict(identity, home="data")},
                        {"identity": dict(identity, home=HOME + "/../x")}, {"identity": dict(identity, home="/other")},
                        {"linux_root": HOME + "/elsewhere"}, {"python": "/usr/bin/python3"},
                        # a WSL system's configuration keeps its own rules
                        {"distribution": "Ubuntu"}):
            with self.subTest(changes=changes), self.assertRaises(wsl_client.WslClientError):
                self.load(**changes)

    def test_no_wsl_system_can_have_the_name(self):
        self.assertNotRegex(native.NATIVE, r"^[A-Za-z0-9._-]+$")

    def test_windows_does_not_start_it(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "wsl-worker.json"
            path.write_text(json.dumps(CONFIG), encoding="utf-8")
            client = wsl_client.WslJobController(folder, config_path=path)
            self.assertTrue(client.on_this_linux)
            with mock.patch.object(wsl_client.sys, "platform", "win32"), \
                    self.assertRaisesRegex(wsl_client.WslClientError, "for Linux itself"):
                client._prefix()
            with mock.patch.object(wsl_client.sys, "platform", "linux"):
                self.assertEqual(client._prefix(), [])

    def test_a_worker_that_does_not_start_is_not_explained_with_windows(self):
        for config, code in ((CONFIG, "startup_failed"), (dict(CONFIG, distribution="Ubuntu"), "access_denied")):
            self.assertEqual(wsl_client.startup_error(config, None, PermissionError("no")).code, code)

    def test_a_folder_whose_name_divides_the_tools_lists(self):
        """The installer refuses it (tests/packaging/check_linux_release.sh)"""
        self.assertEqual(native.dividers("/data/my lab; room 2/metapool"), [])
        self.assertEqual(native.dividers("/data/lab: 2, metapool"), ["a colon", "a comma"])
        self.assertEqual(native.dividers("/data/a\tb\nc"), ["a line break", "a tab"])

    def test_paths(self):
        self.assertEqual(native.local_path("/data/мои данные/a.fq"), PurePosixPath("/data/мои данные/a.fq"))
        for value in (None, "", "/", "a", "a/b", "//server/x", "/a/../b", "/a/./b", "/a//b", "/a/", "/a\nb", "C:\\a"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                native.local_path(value)
        self.assertEqual([native.account_name(uid) for uid in (0, 1000)], ["root", "uid1000"])


class NativeDiskTests(unittest.TestCase):
    MOUNTS = "\n".join((
        "22 1 0:20 /@ / rw,relatime shared:1 - btrfs /dev/nvme0n1p2 rw,subvol=/@",
        "23 22 0:20 /@home /home rw,relatime shared:2 - btrfs /dev/nvme0n1p2 rw,subvol=/@home",
        "24 22 8:1 / /mnt/big\\040disk rw,relatime - btrfs /dev/sda1 rw",
        "25 22 0:41 / /tank rw - zfs tank rw", "26 25 0:42 / /tank/runs rw - zfs tank/runs rw",
        "27 22 8:17 / /homes rw - ext4 /dev/sdb1 rw"))

    def name(self, path):
        with mock.patch.object(disk.os, "stat", return_value=mock.Mock(st_dev=77)):
            return disk._file_system(PurePosixPath(path), self.MOUNTS)

    def test_what_shares_its_free_space_is_one_disk(self):
        self.assertEqual(self.name("/usr/lib"), self.name("/home/me/data"))         # two subvolumes
        self.assertEqual(self.name("/tank/a"), self.name("/tank/runs/b"))           # two datasets
        self.assertEqual(len({self.name(path) for path in ("/", "/mnt/big disk/x", "/tank", "/homes/me")}), 4)
        self.assertEqual(self.name("/homes/me"), "fs77")                            # not /home: its own disk
        for path in ("/", "/tank", "/homes"):
            self.assertRegex(self.name(path), "^(?:" + disk.DRIVE_NAME + ")$")


    def test_a_disk_is_named_by_its_folder(self):
        with mock.patch.object(disk, "_existing", side_effect=lambda path: PurePosixPath(path)), \
                mock.patch.object(disk.os.path, "ismount", side_effect=lambda path: str(path) in ("/", "/data")):
            self.assertEqual(disk.shown_drive("fs77", "/data/my lab/x"), "/data")
            self.assertEqual(disk.shown_drive("fs77", "/home/x"), "/")
        self.assertEqual([disk.shown_drive(drive, "/mnt/g/x") for drive in ("G:", None)], ["G:", "?"])


class NativeTextTests(unittest.TestCase):
    def test_no_wsl_in_the_windows_texts(self):
        with mock.patch.object(i18n.native, "HERE", True):
            for text, shown in (("Connect Linux (WSL)", "Connect Linux"), ("连接 Linux（WSL）", "连接 Linux"),
                                ("Runs in Linux (MetaPool's WSL system) only", "Runs in Linux only"), ("No brackets", "No brackets")):
                self.assertEqual(i18n.without_wsl(text), shown)
        with mock.patch.object(i18n.native, "HERE", False):
            self.assertEqual(i18n.without_wsl("Connect Linux (WSL)"), "Connect Linux (WSL)")


class NativeInstallationTests(unittest.TestCase):
    def test_databases_hosts_and_references_move_together_or_not_at_all(self):
        mover = script("move_databases_linux")
        with tempfile.TemporaryDirectory() as folder:
            old, new = (Path(folder) / f"metapool-wsl-runtime-v{n}" for n in (1, 2))
            for package, manifest in (("databases/nr", "database.json"), ("databases/tiny", "database.json"),
                                      ("hosts/bee", "host.json"), ("hosts/.half", "host.json"),
                                      ("references/silva-144", "reference.json"), ("references/.x.preparing-1", "reference.json")):
                (old / package).mkdir(parents=True)
                (old / package / manifest).write_text("{}", encoding="utf-8")
            with mock.patch.object(mover, "running_workers", return_value=[]):
                found = mover.survey(Path(folder))["runtimes"][0]
            self.assertEqual((found["databases"], found["hosts"], found["references"]), (["nr", "tiny"], ["bee"], ["silva-144"]))
            everything = ["nr", "tiny", "hosts/bee", "references/silva-144"]
            self.assertEqual(script("install_new_pc").held(found), everything)      # the installers count the same
            real = mover.os.rename
            for fails in (3, 4):
                calls = []

                def one_fails(source, target):
                    calls.append(source)
                    if len(calls) == fails:
                        raise OSError("disk")
                    real(source, target)
                with mock.patch.object(mover.os, "rename", one_fails), self.assertRaises(OSError):
                    mover.move([old], new)
                self.assertEqual((mover.held(old), mover.held(new)), (everything, []))
            moved, left = mover.move([old], new)
            self.assertEqual(([entry["name"] for entry in moved], left), (everything, []))
            self.assertEqual((mover.held(old), mover.held(new)), ([], everything))
            mover.move([new], old, {"hosts/bee", "references/silva-144", "nr"})
            self.assertEqual((mover.held(old), mover.held(new)), (["nr", "hosts/bee", "references/silva-144"], ["tiny"]))

    def test_only_the_accounts_own_builds_hold_back_an_update_on_linux_itself(self):
        mover = script("move_databases_linux")
        asked = []

        def running(user, needles=mover.WORKERS):
            asked.append((user, needles))
            return []
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(mover, "running_workers", running):
            mover.survey(Path(folder), 1000)        # install_linux.py, with its own account
            mover.survey(Path(folder))              # inside MetaPool's WSL system: any account, as before
        self.assertEqual([user for user, needles in asked if needles == mover.BUILDERS], [1000, None])
        text = (ROOT / "scripts/install_linux.py").read_text(encoding="utf-8")
        self.assertTrue("found = databases.survey(home, os.getuid())" in text and "running_builds()" not in text)

    def test_a_command_metacleaner_or_metagenus_counts_as_running(self):
        mover = script("move_databases_linux")
        for module in ("metapool.runtime.wsl_worker", "metapool.cli", "metapool.cleaner.cli", "metapool.genus.cli"):
            self.assertIn(module.encode(), mover.WORKERS)

    def test_the_linux_scripts_have_linux_line_ends(self):
        for path in (ROOT / "scripts/linux").iterdir():
            data = path.read_bytes()
            self.assertNotIn(b"\r", data, path.name)
            if path.name != "environment.sh":
                self.assertTrue(data.startswith(b"#!/bin/bash\n"), path.name)

    @unittest.skipUnless((ROOT / ".git").exists(), "the release is made from a commit")
    def test_what_the_linux_release_holds(self):
        builder = script("build_linux_release")
        chosen = builder.names("HEAD")
        for name in ("install.sh", "MetaPool", "MetaCleaner", "tools/metapool", "tools/metacleaner", "tools/build-nr_euk",
                     "tools/build-viruses", "scripts/install_linux.py", "scripts/MetaPool.pyw", "scripts/MetaCleaner.pyw",
                     "MetaGenus", "tools/metagenus", "scripts/MetaGenus.pyw", "docs/metagenus.md", "docs/amplicon_design.md",
                     "scripts/linux/environment.sh", "src/metapool/platform/native.py", "LICENSE",
                     "tests/fixtures/tiny/mono.faa"):
            self.assertIn(name, chosen)
        self.assertEqual([name for name in chosen if name.endswith((".cmd", ".exe", ".fmi", ".ps1", ".pyc"))], [])
        self.assertNotIn("scripts/collect_logs.sh", chosen)          # the collector is the Windows release's
        # a file of the commit that this folder has not: the archive came without it, and its list of sums agreed
        told = builder.git
        builder.git = lambda *what: told(*what) + (b"src/metapool/gone.py\0" if "src/" in what else b"")
        with self.assertRaisesRegex(SystemExit, "src/metapool/gone.py"):
            builder.names("HEAD")
        builder.git = told
        self.assertTrue(all((ROOT / source).is_file() for source in chosen.values()))

    def test_a_script_of_an_archive_finds_there_what_it_imports(self):
        """The builders of the other programs' packages were in the archives without the module that all of them import."""
        own = {path.stem for path in (ROOT / "scripts").glob("*.py")}
        windows = script("build_windows_portable")
        holds = {"Windows": {**windows.application_sources(ROOT), **{"scripts/" + name: ROOT / "scripts" / name for name in windows.INSTALLER_SCRIPTS}}}
        if (ROOT / ".git").exists():
            holds["Linux"] = {name: ROOT / source for name, source in script("build_linux_release").names("HEAD").items()}
        for system, files in holds.items():
            looked = 0
            for name, source in files.items():
                if not name.startswith("scripts/") or not name.endswith((".py", ".pyw")):
                    continue
                looked += 1
                tree = ast.parse(Path(source).read_text(encoding="utf-8"))
                asked = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
                asked |= {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
                self.assertEqual({module for module in asked & own if f"scripts/{module}.py" not in files}, set(), f"{system}: {name}")
            self.assertGreater(looked, 15)

    def test_an_archive_brings_every_library_its_programs_name(self):
        """cutadapt's modules name libpthread.so.0, which came from the system; an older system's does not fit the archive's C library."""
        def elf(*libraries: str) -> bytes:      # the smallest program that names them: two entries of its table, the names, the list
            names = b"\0" + b"".join(name.encode() + b"\0" for name in libraries)
            at, base = 64 + 2 * 56, 0x1000
            listed = b"".join(struct.pack("<QQ", 1, names.index(b"\0" + name.encode() + b"\0") + 1) for name in libraries)
            listed += struct.pack("<QQQQ", 5, base + at, 0, 0)
            size = at + len(names) + len(listed)
            return (b"\x7fELF\x02\x01\x01".ljust(16, b"\0") + struct.pack("<HHIQQQIHHHHHH", 3, 62, 1, 0, 64, 0, 0, 64, 56, 2, 0, 0, 0)
                    + struct.pack("<IIQQQQQQ", 1, 4, 0, base, base, size, size, 4096)
                    + struct.pack("<IIQQQQQQ", 2, 4, at + len(names), base + at + len(names), 0, len(listed), len(listed), 8) + names + listed)

        def packages(**programs: bytes) -> bytes:
            kept = io.BytesIO()
            with tarfile.open(fileobj=kept, mode="w") as tar:
                for name, data in {"engines/kaiju/one/runtime/libc.so.6": elf(), "engines/kaiju/one/runtime/libz.so.1": elf("libc.so.6"),
                                   **{name.replace("__", "/"): data for name, data in programs.items()}}.items():
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
            return kept.getvalue()
        builder = script("build_linux_release")
        self.assertEqual(builder.libraries_named(elf("libz.so.1", "libc.so.6")), {"libz.so.1", "libc.so.6"})
        self.assertEqual([builder.libraries_named(data) for data in (elf(), b"#!/bin/bash\n", b"")], [set()] * 3)
        python = {"linux/python/bin/python3.12": elf("libc.so.6"), "linux/python/libraries/libc.so.6": elf(), "README.md": b"# MetaPool"}
        engine = {"engines__kaiju__one__libexec__kaiju": elf("libz.so.1", "libc.so.6")}
        self.assertEqual(builder.brings_its_libraries(python, packages(**engine)), 5)
        with self.assertRaisesRegex(SystemExit, "engines/kaiju/one/libexec/kaiju names .* does not bring: libdl.so.2"):
            builder.brings_its_libraries(python, packages(engines__kaiju__one__libexec__kaiju=elf("libdl.so.2")))
        module = {"tools__cutadapt__two__lib__module.so": elf("libpthread.so.0", "libc.so.6")}     # Python runs it, so with Python's
        with self.assertRaisesRegex(SystemExit, "tools/cutadapt/two/lib/module.so names .* does not bring: libpthread.so.0"):
            builder.brings_its_libraries(python, packages(**module))
        self.assertEqual(builder.brings_its_libraries({**python, "linux/python/libraries/libpthread.so.0": elf("libc.so.6")}, packages(**module)), 6)


if __name__ == "__main__":
    unittest.main()
