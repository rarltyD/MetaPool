"""MetaPool.exe, MetaCleaner.exe, MetaGenus.exe and the .cmd files of the portable folder: what each starts, with what.

The Python they start is a small program that writes down its command line and environment."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)

ROOT = Path(__file__).resolve().parents[2]


def script(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


launchers = script("windows_launchers")
build = script("build_windows_portable")

RECORDER = r"""
using System; using System.IO; using System.Text;
class Recorder {
    static int Main(string[] arguments) {
        var text = new StringBuilder();
        text.AppendLine("program=" + System.Reflection.Assembly.GetExecutingAssembly().Location);
        text.AppendLine("folder=" + Directory.GetCurrentDirectory());
        foreach (string argument in arguments) text.AppendLine("argument=" + argument);
        foreach (string name in new[] { "PYTHONPATH", "PYTHONHOME", "TCLLIBPATH", "TCL_LIBRARY", "TK_LIBRARY" })
            text.AppendLine(name + "=" + Environment.GetEnvironmentVariable(name));
        string file = Environment.GetEnvironmentVariable("METAPOOL_RECORD") + "-" + Guid.NewGuid().ToString("N");
        File.WriteAllText(file + ".part", text.ToString(), new UTF8Encoding(false));
        File.Move(file + ".part", file + ".txt");
        return 0;
    }
}
"""


@unittest.skipUnless(os.name == "nt" and launchers.compiler().is_file(), "Windows and its C# compiler")
class WindowsLauncherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temporary.cleanup)
        base = Path(cls.temporary.name)
        (base / "recorder.cs").write_text(RECORDER, encoding="utf-8")
        for name, target in (("pythonw.exe", "winexe"), ("python.exe", "exe")):
            subprocess.run([str(launchers.compiler()), "/nologo", f"/target:{target}", f"/out:{name}", "recorder.cs"],
                           cwd=base, check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=120)
        cls.programs = {app: launchers.compile_launcher(app) for app in launchers.APPS}
        # A folder a user may choose: spaces, Cyrillic, characters cmd.exe treats in its own way
        cls.folder = base / "Мои программы & (1)!" / "MetaPool-1.0"
        python = cls.folder / "runtime" / "python"
        python.mkdir(parents=True)
        for name in ("pythonw.exe", "python.exe"):
            (python / name).write_bytes((base / name).read_bytes())
        (cls.folder / "scripts").mkdir()
        for name in ("portable_bootstrap.py", "install_new_pc.py"):
            (cls.folder / "scripts" / name).write_text("", encoding="utf-8")
        for app, data in cls.programs.items():
            (cls.folder / f"{app}.exe").write_bytes(data)
        (cls.folder / "tools").mkdir()
        for name, data in {"Install-MetaPool.cmd": build.install_launcher(),
                           "tools/Attach-MetaPool-Disk.cmd": build.install_launcher("--attach"),
                           **{f"tools/{app}.cmd": build.launcher(app) for app in build.APPS}}.items():
            (cls.folder / name).write_bytes(data)

    def started(self, name: str, *arguments: str, expected: int = 1) -> list[dict]:
        """What the folder's Python was started with, by a file started from another folder."""
        with tempfile.TemporaryDirectory() as records:
            environment = dict(os.environ, METAPOOL_RECORD=str(Path(records) / "record"), PYTHONPATH="C:\\other",
                               PYTHONHOME="C:\\other", TCLLIBPATH="C:\\other", TCL_LIBRARY="C:\\other")
            command = [str(self.folder / name), *arguments]
            if name.endswith(".cmd"):
                command = f'"{os.environ["COMSPEC"]}" /d /s /c ""{command[0]}" {" ".join(arguments)}"'
            done = subprocess.run(command, cwd=records, env=environment, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
            self.assertEqual(done.returncode, 0, done.stdout.decode(errors="replace") + done.stderr.decode(errors="replace"))
            limit = time.monotonic() + 30  # the window's launchers do not wait for what they start
            while len(files := sorted(Path(records).glob("record-*.txt"), key=lambda file: file.stat().st_mtime_ns)) < expected:
                self.assertLess(time.monotonic(), limit, "the folder's Python was not started")
                time.sleep(0.05)
            found = []
            for file in files:
                lines = [line.partition("=") for line in file.read_text(encoding="utf-8").splitlines()]
                found.append({"arguments": [value for key, _, value in lines if key == "argument"],
                              **{key: value for key, _, value in lines if key != "argument"}})
            return found

    def assert_window(self, record: dict, app: str) -> None:
        python = self.folder / "runtime" / "python"
        self.assertEqual(Path(record["program"]).resolve(), (python / "pythonw.exe").resolve())
        self.assertEqual(record["arguments"][:2], ["-I", "-B"])
        self.assertEqual(Path(record["arguments"][2]).resolve(), (self.folder / "scripts" / "portable_bootstrap.py").resolve())
        self.assertIn(record["arguments"][3:], [["--launch", "--app", app]] + ([["--launch"]] if app == "MetaPool" else []))
        for name in ("PYTHONPATH", "PYTHONHOME", "TCLLIBPATH"):  # another Python on the PC lends nothing
            self.assertEqual(record[name], "", name)
        self.assertEqual(Path(record["TCL_LIBRARY"]).resolve(), (python / "tcl" / "tcl8.6").resolve())
        self.assertEqual(Path(record["TK_LIBRARY"]).resolve(), (python / "tcl" / "tk8.6").resolve())

    def test_the_programs_start_their_window_through_the_folder_check(self):
        for app in launchers.APPS:
            with self.subTest(app=app):
                record, = self.started(f"{app}.exe")
                self.assert_window(record, app)
                self.assertEqual(Path(record["folder"]).resolve(), self.folder.resolve())

    def test_the_cmd_files_in_tools_do_the_same(self):
        for app in launchers.APPS:
            with self.subTest(app=app):
                record, = self.started(f"tools/{app}.cmd")
                self.assert_window(record, app)

    def test_the_installer_checks_the_folder_and_passes_its_options(self):
        for name, given, passed in (("Install-MetaPool.cmd", ["--location", "E:\\MetaPool\\wsl"], ["--location", "E:\\MetaPool\\wsl"]),
                                    ("tools/Attach-MetaPool-Disk.cmd", ["--replace-missing"], ["--attach", "--replace-missing"])):
            with self.subTest(name=name):
                check, install = self.started(name, *given, expected=2)
                self.assertEqual(Path(check["arguments"][2]).resolve(), (self.folder / "scripts" / "portable_bootstrap.py").resolve())
                self.assertEqual(check["arguments"][3:], [])
                self.assertEqual(Path(install["arguments"][2]).resolve(), (self.folder / "scripts" / "install_new_pc.py").resolve())
                self.assertEqual(install["arguments"][3:], passed)

    def test_the_same_source_gives_the_same_file(self):
        time.sleep(1.1)  # the compiler writes the time in seconds
        self.assertEqual(launchers.compile_launcher("MetaPool"), self.programs["MetaPool"])
        self.assertEqual(len(set(self.programs.values())), 3)

    def test_the_programs_need_no_rights_and_open_no_console(self):
        for app, data in self.programs.items():
            with self.subTest(app=app):
                header = int.from_bytes(data[0x3C:0x40], "little")
                self.assertEqual(int.from_bytes(data[header + 24 + 68:header + 24 + 70], "little"), 2)  # a window program
                self.assertIn(b'level="asInvoker"', data)
                self.assertIn(app.encode("utf-16-le"), data)


class LauncherSourceTests(unittest.TestCase):
    def test_every_program_of_the_folder_is_known_everywhere(self):
        """The .exe files, the .cmd files, what they start, the folder check that they start it through, Linux's own names."""
        check = script("verify_windows_portable")
        self.assertEqual(build.APPS, tuple(launchers.APPS))
        self.assertEqual(check.MAY_BE_ABSENT, {f"{app}.exe" for app in build.APPS})
        self.assertEqual(script("build_linux_release").PROGRAMS, {"install.sh", *build.APPS})
        accepted = (ROOT / "scripts/verify_windows_portable.py").read_text(encoding="utf-8")
        self.assertIn(f'choices=({", ".join(json.dumps(app) for app in build.APPS)})', accepted)
        for app in build.APPS:
            self.assertTrue((ROOT / f"{app}.pyw").is_file(), app)

    def test_a_file_that_is_not_a_net_program_is_refused(self):
        for data in (b"", b"MZ" + bytes(200), b"\x7fELF" + bytes(200)):
            with self.subTest(data=data[:4]), self.assertRaises((ValueError, IndexError, launchers.struct.error)):
                launchers.without_build_identity(data)

    def test_the_list_of_tools_names_only_what_is_there(self):
        disk = b"MetaPool-Disk.cmd"
        self.assertEqual(build.tools_readme(True).count(disk), 2)
        self.assertNotIn(disk, build.tools_readme(False))
        for data in (build.tools_readme(True), build.tools_readme(False)):
            self.assertEqual(data.count(b"\n"), data.count(b"\r\n"))
            self.assertNotIn(b"{", data)

    def test_the_cmd_files_are_ascii_with_windows_line_ends(self):
        for data in (*map(build.launcher, build.APPS), build.install_launcher(), build.install_launcher("--detach"), build.collect_launcher()):
            self.assertTrue(data.isascii())
            self.assertEqual(data.count(b"\n"), data.count(b"\r\n"))

    def test_the_log_collector_is_in_the_release_and_started_for_its_own_folder(self):
        """It was not part of the release; it had to be carried beside it."""
        data = build.collect_launcher().decode("ascii")
        self.assertIn('-File "%HERE%scripts\\collect_logs.ps1"', data)
        self.assertIn('-MetaPool "%FOLDER%" -To "%FOLDER%"', data)
        self.assertIn('set "FOLDER=%HERE:~0,-1%"', data)       # the folder without its last backslash
        self.assertIn(b"Collect-MetaPool-logs.cmd", build.tools_readme(False))
        self.assertIn(b"Collect-MetaPool-logs.cmd", build.tools_readme(True))
        self.assertTrue((ROOT / "scripts" / "collect_logs.sh").is_file())
        sources = build.application_sources(ROOT)               # the collector and its Linux half are carried in the folder
        self.assertIn("scripts/collect_logs.ps1", sources)
        self.assertIn("scripts/collect_logs.sh", sources)


if __name__ == "__main__":
    unittest.main()
