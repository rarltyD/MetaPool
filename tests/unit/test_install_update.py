"""Which databases an update moves, and that they come back when anything fails after the move.

An update that stopped after its new runtime was installed left that runtime without databases. The next try, from
a new release folder, took it for the one in use, moved nothing and ended «Done. Databases: none»."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)

ROOT = Path(__file__).resolve().parents[2]


def script(name):
    spec = importlib.util.spec_from_file_location(name + "_for_update_test", ROOT / "scripts" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    with mock.patch.object(sys, "path", list(sys.path)):
        spec.loader.exec_module(module)
    return module


installer = script("install_new_pc")
mover = script("move_databases_linux")
HOME = "/home/metapool/metapool-wsl-runtime-v"
# the mover as a program that sees no MetaPool at work: on Linux a window may be open while the tests run
MOVER = ("import sys; sys.path.insert(0, sys.argv.pop(1)); import move_databases_linux as mover; "
         "mover.running_workers = lambda *_: []; mover.main()")


def enter(case, context):
    """TestCase.enterContext of Python 3.11."""
    value = context.__enter__()
    case.addCleanup(context.__exit__, None, None, None)
    return value


def runtime(number, databases=(), hosts=(), complete=True, runs=(), references=()):
    return {"root": HOME + str(number), "number": number, "complete": complete, "databases": list(databases),
            "hosts": list(hosts), "references": list(references),
            "unfinished_runs": [{"run_id": run, "state": "cancelled"} for run in runs]}


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(enter(self, tempfile.TemporaryDirectory()))
        enter(self, mock.patch.object(installer, "ROOT", self.folder))

    def used_here(self, number, distribution="MetaPool-Ubuntu-24.04"):
        (self.folder / "wsl-worker.json").write_text("{}", encoding="utf-8")
        enter(self, mock.patch.object(installer, "load_worker_config", return_value={
            "linux_root": HOME + str(number), "distribution": distribution}))

    def source(self, *runtimes):
        return installer.source_runtime(list(runtimes), "MetaPool-Ubuntu-24.04")["number"]

    def test_a_new_folder_takes_the_newest_runtime_that_holds_databases(self):
        self.assertEqual(self.source(runtime(11, ["nr_euk"]), runtime(12)), 11)      # 12: an update that stopped
        self.assertEqual(self.source(runtime(9, ["old"]), runtime(11, ["nr_euk"])), 11)
        self.assertEqual(self.source(runtime(11, hosts=["bee"]), runtime(12)), 11)
        self.assertEqual(self.source(runtime(11, references=["silva-144"]), runtime(12)), 11)
        self.assertEqual(self.source(runtime(10), runtime(11)), 11)                  # none holds any

    def test_a_folder_in_use_takes_its_own(self):
        self.used_here(11)
        self.assertEqual(self.source(runtime(11, ["nr_euk"]), runtime(12, ["stranded"])), 11)
        self.assertEqual(self.source(runtime(9, ["old"]), runtime(11), runtime(12, ["nr_euk"])), 11)
        # its own is empty and so is what is newer: what the first «Databases: none» left behind
        self.assertEqual(self.source(runtime(9, ["old"]), runtime(10, ["nr_euk"]), runtime(11)), 10)
        self.assertEqual(self.source(runtime(10), runtime(11), runtime(12)), 11)

    def test_a_configuration_of_another_wsl_system_does_not_count(self):
        self.used_here(9, "MetaPool-SSD")
        self.assertEqual(self.source(runtime(9, ["old"]), runtime(11, ["nr_euk"])), 11)


class UpdateTests(unittest.TestCase):
    """install_new_pc.update with the mover itself on real folders in place of WSL."""

    def setUp(self):
        self.folder = Path(enter(self, tempfile.TemporaryDirectory()))
        self.app, self.home = self.folder / "app", self.folder / "home"
        (self.app / "linux").mkdir(parents=True)
        (self.app / "linux/linux-packages-lock.json").write_text("{}", encoding="utf-8")
        self.said, self.asked = [], []

    def make(self, number, *names, run=None, complete=True):
        root = self.home / f"metapool-wsl-runtime-v{number}"
        for name in names:
            folder = root / ("hosts/" + name[5:] if name.startswith("host:") else "databases/" + name)
            folder.mkdir(parents=True)
            (folder / ("host.json" if name.startswith("host:") else "database.json")).write_text(
                json.dumps({"from": number}), encoding="utf-8")
        root.mkdir(parents=True, exist_ok=True)
        if complete:
            (root / "worker-manifest.json").write_text("{}", encoding="utf-8")
        if run:
            (root / "runs" / run).mkdir(parents=True)
            (root / "runs" / run / "state.json").write_text('{"state": "cancelled"}', encoding="utf-8")
        return root

    def held(self, number):
        root = self.home / f"metapool-wsl-runtime-v{number}"
        return mover.databases(root) + ["host:" + name for name in mover.hosts(root)]

    def run_step(self, argv, log, *, timeout):
        """installer.run: the mover on this PC's folders; the other steps answer what they would."""
        words = [str(word) for word in argv]
        if "/usr/bin/wslpath" in words:
            return "/mnt/a/app\n"
        if words[-1].startswith("/mnt/a/app/linux"):
            return "{}\n"
        at = words.index("/mnt/a/app/scripts/move_databases_linux.py")
        paths = [str(self.home) + word[len("/home/metapool"):] if word.startswith("/home/metapool") else word
                 for word in words[at + 1:]]
        done = subprocess.run([sys.executable, "-B", "-c", MOVER, str(ROOT / "scripts"), *paths],
                              capture_output=True, text=True)
        if done.returncode:
            raise installer.InstallError(f"Step {log.name} failed: " + done.stderr.strip())
        text = done.stdout
        for form in (str(self.home).replace("\\", "\\\\"), str(self.home)):
            text = text.replace(form, "/home/metapool")
        return text.replace("\\\\", "/")

    def update(self, answers=(), fail=None, accept=False):
        """One update from a new release folder; fail: what the new runtime does once the databases are in it."""
        answers = iter(answers)

        def answer(question):
            self.asked.append(question)
            try:
                return next(answers)
            except StopIteration:
                raise EOFError from None

        def install_worker(args, wsl, log, summary, mount, packages, linux_root, *, move, move_back):
            new = self.home / linux_root.rsplit("/", 1)[1]
            new.mkdir()
            (new / "worker-manifest.json").write_text("{}", encoding="utf-8")
            config = {"linux_root": linux_root, "runtime_id": "r"}

            def catalog():
                if fail == "catalogue" and mover.databases(new):
                    raise RuntimeError("the database list failed")
                return {"databases": {name: {"db_id": name} for name in mover.databases(new)},
                        "damaged": [{"db_id": "bad", "error": "a wrong length"}] if fail == "refused" else []}
            probe = SimpleNamespace(connect=lambda: {}, catalog=catalog, close=lambda: None)
            activate = mock.Mock(side_effect=OSError("no space on the Windows disk") if fail == "activation" else None)
            with mock.patch.object(installer, "WslJobController", return_value=probe), \
                    mock.patch.object(installer, "load_worker_config"), \
                    mock.patch.object(installer, "remember_worker_config"), \
                    mock.patch.object(installer, "activate_worker_config", activate):
                return installer.select_worker(config, log, summary, move=move, move_back=move_back)

        args = SimpleNamespace(distribution="MetaPool-Ubuntu-24.04", accept_unfinished=accept)
        log = Path(tempfile.mkdtemp(dir=self.folder))
        summary = {}
        with mock.patch.object(installer, "ROOT", self.app), mock.patch.object(installer, "LINUX", self.app / "linux"), \
                mock.patch.object(installer, "run", self.run_step), mock.patch.object(installer, "say", self.said.append), \
                mock.patch("builtins.input", answer), mock.patch.object(installer, "install_worker", install_worker):
            installer.update(args, SimpleNamespace(executable="wsl.exe"), log, summary)
        return summary

    def test_the_next_try_finds_the_databases_an_update_that_stopped_left(self):
        self.make(11, "nr_euk", "host:bee")
        self.make(12)                                       # installed, but its database list was never asked
        summary = self.update()
        self.assertEqual(self.held(13), ["nr_euk", "host:bee"])
        self.assertEqual((self.held(11), summary["databases"]), ([], ["nr_euk"]))
        self.assertIn("Done. Databases: nr_euk. Open MetaPool.exe.", self.said)

    def test_whatever_fails_after_the_move_brings_the_databases_back(self):
        self.make(11, "nr_euk", "viruses", "host:bee")
        for number, fail in ((12, "catalogue"), (13, "activation")):
            with self.subTest(fail), self.assertRaises((RuntimeError, OSError)):
                self.update(fail=fail)
            self.assertEqual((self.held(11), self.held(number)), (["nr_euk", "viruses", "host:bee"], []))

    def test_older_databases_are_named_and_moved_only_with_a_yes(self):
        self.make(9, "tiny", "old_project")
        self.make(11, "nr_euk", "tiny")
        self.update()
        self.assertIn("v9: old_project, tiny", " ".join(self.said))
        self.assertEqual((self.held(9), self.held(12)), (["old_project", "tiny"], ["nr_euk", "tiny"]))
        self.update(answers=["YES"])
        self.assertEqual((self.held(9), self.held(13)), (["tiny"], ["nr_euk", "old_project", "tiny"]))
        self.assertEqual(json.loads((self.home / "metapool-wsl-runtime-v13/databases/tiny/database.json").read_text()),
                         {"from": 11})                      # its own, not the older one of the same name
        self.assertTrue(any("tiny of metapool-wsl-runtime-v9 stays there" in line for line in self.said), self.said)

    def test_jobs_of_every_runtime_whose_databases_move_are_asked_about(self):
        (self.app / "wsl-worker.json").write_text("{}", encoding="utf-8")
        self.make(11, "nr_euk")
        self.make(12, "viruses", run="job-of-12")
        config = {"linux_root": HOME + "11", "distribution": "MetaPool-Ubuntu-24.04"}
        with mock.patch.object(installer, "load_worker_config", return_value=config):
            with self.assertRaisesRegex(installer.InstallError, "Update stopped before any change"):
                self.update()
            self.assertEqual((self.held(11), self.held(12)), (["nr_euk"], ["viruses"]))
            summary = self.update(accept=True)
        self.assertEqual(self.held(13), ["nr_euk", "viruses"])
        self.assertEqual([entry["run_id"] for entry in summary["unfinished_runs_left"]], ["job-of-12"])

    def test_a_database_the_new_version_refuses_is_named(self):
        self.make(11, "nr_euk")
        self.update(fail="refused")
        self.assertTrue(any("Database bad is here, but this version does not use it: a wrong length" in line
                            for line in self.said), self.said)


class MoverTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(enter(self, tempfile.TemporaryDirectory()))
        self.old, self.new = self.folder / "metapool-wsl-runtime-v1", self.folder / "metapool-wsl-runtime-v2"
        for name in ("a", "b"):
            (self.old / "databases" / name).mkdir(parents=True)
            (self.old / "databases" / name / "database.json").write_text("{}", encoding="utf-8")

    def test_a_stop_between_two_renames_brings_the_first_back(self):
        real, calls = os.rename, []

        def interrupted(source, target):
            calls.append(target)
            if len(calls) == 2:
                raise KeyboardInterrupt
            real(source, target)
        with mock.patch.object(mover.os, "rename", interrupted), self.assertRaises(KeyboardInterrupt):
            mover.move([self.old], self.new)
        self.assertEqual((mover.databases(self.old), mover.databases(self.new)), (["a", "b"], []))

    def test_one_that_cannot_go_back_does_not_keep_the_others(self):
        for name in ("c",):
            (self.old / "databases" / name).mkdir()
            (self.old / "databases" / name / "database.json").write_text("{}", encoding="utf-8")
        real, calls = os.rename, []

        def failing(source, target):
            calls.append((Path(source).name, Path(target).parents[1].name[-1]))
            if calls[-1] in (("c", "2"), ("b", "1")):
                raise OSError("disk")
            real(source, target)
        with mock.patch.object(mover.os, "rename", failing), \
                self.assertRaisesRegex(SystemExit, "could not be moved back: .*b"):
            mover.move([self.old], self.new)
        self.assertEqual((mover.databases(self.old), mover.databases(self.new)), (["a", "c"], ["b"]))

    def test_nothing_moves_from_under_a_program_that_uses_it(self):
        argv = ["move_databases_linux.py", "--source", str(self.old), "--destination", str(self.new)]
        seen = []

        def running(user, needles):
            seen.append(needles)
            return [77] if needles == (os.fsencode(str(self.old)) + b"/",) else []
        with mock.patch.object(mover, "running_workers", running), mock.patch.object(sys, "argv", argv), \
                contextlib.redirect_stdout(io.StringIO()) as printed:
            with self.assertRaisesRegex(SystemExit, "at work with these databases .*77"):
                mover.main()
            self.assertEqual(mover.databases(self.old), ["a", "b"])
            # the way back asks nothing: the databases belong where they came from
            with mock.patch.object(sys, "argv", [*argv, "--names", "a"]):
                mover.main()
        self.assertEqual(json.loads(printed.getvalue())["moved"], [{"name": "a", "from": str(self.old)}])


@unittest.skipUnless(os.name == "nt", "the installer runs on Windows only")
class WindowsInstallerTests(unittest.TestCase):
    def main(self, *words, wsl, **patches):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(sys, "argv", ["install_new_pc.py", *words]), \
                mock.patch.object(installer, "new_log_folder", return_value=Path(folder)), \
                mock.patch.object(installer, "probe_wsl", return_value=wsl), \
                mock.patch.multiple(installer, only_installer=mock.Mock(), **patches), \
                contextlib.redirect_stdout(io.StringIO()) as printed:
            return installer.main(), printed.getvalue()

    def test_a_second_installer_at_the_same_time_is_refused(self):
        name = f"Local\\MetaPool-installer-test-{os.getpid()}"       # not the real one: test files run side by side
        held = installer.only_installer(name)
        self.assertTrue(held)
        try:
            code = (f"import sys; sys.path[:0] = [{str(ROOT / 'scripts')!r}]; import install_new_pc as i\n"
                    f"try:\n    i.only_installer({name!r})\nexcept i.InstallError as error:\n    print(error)")
            said = subprocess.run([sys.executable, "-I", "-B", "-c", code], capture_output=True, text=True, timeout=60)
            self.assertIn("Another MetaPool installation is at work", said.stdout, said.stderr)
        finally:
            installer.ctypes.windll.kernel32.CloseHandle(installer.ctypes.c_void_p(held))

    def test_wsl_that_does_not_answer_in_time_is_not_called_missing(self):
        slow = SimpleNamespace(installed=False, executable="wsl.exe", distributions=(),
                               commands=[SimpleNamespace(timed_out=True)])
        code, said = self.main("--update", wsl=slow)
        self.assertEqual(code, 1)
        self.assertIn("did not answer within a minute", said)
        self.assertNotIn("WSL is not installed", said)
        missing = SimpleNamespace(installed=False, executable=None, distributions=(), commands=[])
        self.assertIn("WSL is not installed", self.main("--update", wsl=missing)[1])

    def test_an_update_goes_to_the_system_this_folder_uses(self):
        ready = SimpleNamespace(installed=True, executable="wsl.exe", distributions=("MetaPool-SSD",), commands=[])
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "wsl-worker.json").write_text("{}", encoding="utf-8")
            update = mock.Mock(return_value=0)
            code, _ = self.main("--update", wsl=ready, ROOT=Path(folder), update=update, memory_note=mock.Mock(),
                                load_worker_config=mock.Mock(return_value={"distribution": "MetaPool-SSD"}))
        self.assertEqual((code, update.call_args.args[0].distribution), (0, "MetaPool-SSD"))


if __name__ == "__main__":
    unittest.main()
