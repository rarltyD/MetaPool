"""Compacting MetaPool's Linux disk from the window (platform/compact.py).

Nothing is compacted unless every WSL system has let go of the file. Windows compacts it for this process,
as this user; a disk taken again just before is waited for again; every attempt leaves a line in compact.log.
Only when Windows refuses this user is diskpart asked as administrator: a path diskpart cannot read from a
script is named by its short name or a Latin junction that is removed afterwards; a refusal of administrator
rights or a failed diskpart says so, with Windows' reason too, and leaves the disk as it was. The batch names every program by its full path in System32, each compaction writes its own folder (removed
afterwards), one compaction runs at a time, and after a failed one the disk is detached after a pause and must
be free again. The elevated step (UAC, diskpart) is replaced here; a real Linux disk is compacted by
tests/packaging/check_compact.py."""
import ctypes
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from metapool.platform import compact
from metapool.runtime.store import exclusive_file

SYSTEM = "C:\\Windows\\System32"


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class CompactTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name).resolve()
        self.disk = self.base / "wsl" / "ext4.vhdx"
        self.disk.parent.mkdir()
        self.disk.write_bytes(b"\0" * 4096)
        self.calls = []
        self.written = {}

    def tearDown(self):
        self.temporary.cleanup()

    def elevate(self, code=0, said="DiskPart successfully compacted the virtual disk file.", shrink=True):
        def run(batch: Path):
            self.calls.append(("elevate", batch))
            # what the window wrote, read while it is there (the folder goes afterwards); CRLF as written
            self.written = {name: (batch.parent / name).read_bytes() for name in ("compact.txt", "detach.txt",
                                                                                   "compact.cmd")}
            self.calls.append(("script", self.written["compact.txt"].decode("ascii")))
            (batch.parent / "diskpart.log").write_text(said, encoding="ascii")
            if shrink:
                self.disk.write_bytes(b"\0" * 1024)
            return code
        return run

    def itself(self, *codes):
        """Windows' own compaction: an error for each code, then it is done."""
        codes = list(codes)

        def run(disk: Path):
            self.calls.append(("itself", disk))
            if codes:
                raise compact.WindowsRefused(codes.pop(0))
            disk.write_bytes(b"\0" * 1024)
        return run

    def log(self):
        text = (self.base / "work" / "compact" / "compact.log").read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines()]

    def run_compact(self, **changes):
        """By default Windows refuses this user (5, «Access is denied»), and diskpart does it."""
        clock = Clock()
        options = dict(workdir=self.base / "work" / "compact", shutdown=lambda wsl: self.calls.append(("shutdown", wsl)),
                       held=lambda disk: False, itself=lambda disk: self.itself(5)(disk), elevate=self.elevate(),
                       short=lambda path: None,
                       junction=lambda target, link: self.fail("no junction for a Latin path"),
                       links_root=self.base / "links", sleep=clock.sleep, clock=clock, system=SYSTEM,
                       lock=self.base / "compact.lock")
        options.update(changes)
        return compact.compact(self.disk, **options)

    def test_windows_compacts_it_as_this_user(self):
        report = self.run_compact(itself=self.itself(), elevate=lambda batch: self.fail("nobody is asked for rights"))
        self.assertEqual(self.calls, [("shutdown", None), ("itself", self.disk)])       # WSL is stopped first
        self.assertEqual((report["by"], report["attempts"]), ("windows", 1))
        self.assertEqual((report["before"]["disk_bytes"], report["after"]["disk_bytes"]), (4096, 1024))
        self.assertNotIn("refused", report)
        self.assertEqual(self.log(), [report])
        self.assertEqual([path.name for path in (self.base / "work" / "compact").iterdir()], ["compact.log"])

    def test_a_disk_taken_again_just_before_stops_wsl_again(self):
        never = {"elevate": lambda batch: self.fail("diskpart cannot open a held disk either")}
        for code in (compact.ERROR_SHARING_VIOLATION, compact.ERROR_LOCK_VIOLATION):
            with self.subTest(code=code):
                self.calls.clear()
                self.disk.write_bytes(b"\0" * 4096)
                report = self.run_compact(itself=self.itself(code), **never)
                self.assertEqual([call[0] for call in self.calls], ["shutdown", "itself"] * 2)
                self.assertEqual((report["by"], report["attempts"], report["after"]["disk_bytes"]), ("windows", 2, 1024))
        self.calls.clear()
        with self.assertRaisesRegex(compact.CompactError, "still holds"):               # something starts it each time
            self.run_compact(itself=self.itself(32, 32, 32, 32), **never)
        self.assertEqual([call[0] for call in self.calls], ["shutdown", "itself"] * compact.ATTEMPTS)
        self.assertIn("still holds", self.log()[-1]["error"])

    def test_every_attempt_leaves_a_line_and_the_log_stops_nothing(self):
        self.run_compact()
        with self.assertRaises(compact.CompactError):
            self.run_compact(elevate=self.elevate(code=1, said="Access is denied.", shrink=False))
        done, failed = self.log()
        self.assertEqual((done["by"], done["attempts"], done["disk"]), ("diskpart", 1, str(self.disk)))
        self.assertIn("successfully compacted", done["said"])
        self.assertIn("(Windows error 5)", done["refused"])
        self.assertEqual(failed["by"], "diskpart")
        self.assertNotIn("after", failed)
        for words in ("exit code 1", "Access is denied.", "(Windows error 5)"):
            self.assertIn(words, failed["error"])
        # a work folder that cannot be written: the disk is compacted all the same
        (self.base / "a file").write_bytes(b"")
        report = self.run_compact(itself=self.itself(), workdir=self.base / "a file")
        self.assertEqual(report["by"], "windows")

    @unittest.skipUnless(os.name == "nt", "Windows' own virtual disks")
    def test_windows_answers_for_a_real_virtual_disk(self):
        disk = self.base / "Données Диск 盘" / "real.vhdx"       # any name: it goes to Windows as it is
        disk.parent.mkdir()
        self.make_disk(disk)
        before = disk.stat().st_size
        compact.compact_file(disk)                              # as this user, whoever runs the tests
        self.assertLessEqual(disk.stat().st_size, before)
        report = self.run_real(disk)
        self.assertEqual((report["by"], report["attempts"]), ("windows", 1))
        os.chmod(disk, 0o444)                                   # a read-only file
        try:
            with self.assertRaises(compact.WindowsRefused) as caught:
                compact.compact_file(disk)
        finally:
            os.chmod(disk, 0o666)
        self.assertEqual(caught.exception.code, 5)
        self.assertRegex(str(caught.exception), r"^.{3,} \(Windows error 5\)$")         # in Windows' language
        self.disk.write_bytes(b"no virtual disk" * 500)
        with self.assertRaises(compact.WindowsRefused):
            compact.compact_file(self.disk)
        self.assertEqual(self.disk.read_bytes(), b"no virtual disk" * 500)

    def run_real(self, disk: Path) -> dict:
        self.disk = disk
        return self.run_compact(itself=compact.compact_file, held=compact.in_use,
                                elevate=lambda batch: self.fail("nobody is asked for rights"))

    def make_disk(self, path: Path) -> None:
        """An empty VHDX of 1 GiB that grows as it is written, as WSL's (4 MiB on the drive)."""
        from ctypes import wintypes

        class Create(ctypes.Structure):
            _fields_ = [("Version", wintypes.DWORD), ("UniqueId", ctypes.c_ubyte * 16), ("MaximumSize", ctypes.c_ulonglong),
                        ("BlockSizeInBytes", wintypes.ULONG), ("SectorSizeInBytes", wintypes.ULONG),
                        ("ParentPath", wintypes.LPCWSTR), ("SourcePath", wintypes.LPCWSTR)]

        kind = (ctypes.c_ulong * 5)(3, 0xEC984AEC, 0x47E9A0F9, 0x41711F90, 0x5B34665A)      # VHDX, Microsoft
        handle = wintypes.HANDLE()
        error = ctypes.WinDLL("virtdisk.dll").CreateVirtualDisk(
            kind, ctypes.c_wchar_p(str(path)), 0x00100000, None, 0, 0, ctypes.byref(Create(Version=1, MaximumSize=1 << 30)),
            None, ctypes.byref(handle))
        if error:
            self.skipTest(f"Windows makes no virtual disk here: {error}")
        ctypes.WinDLL("kernel32").CloseHandle(handle)

    def test_diskpart_compacts_it_read_only_when_windows_refuses_this_user(self):
        report = self.run_compact()
        self.assertEqual([call[0] for call in self.calls], ["shutdown", "itself", "elevate", "script"])
        script = self.calls[3][1]
        self.assertEqual(script, f'select vdisk file="{self.disk}"\r\nattach vdisk readonly\r\ncompact vdisk\r\n'
                                 'detach vdisk\r\nexit\r\n')
        self.assertEqual(self.written["detach.txt"].decode("ascii"), f'select vdisk file="{self.disk}"\r\ndetach vdisk\r\nexit\r\n')
        batch = self.written["compact.cmd"]
        self.assertTrue(batch.isascii())
        # every program by its full path in System32: none of the same name in the work folder runs
        self.assertIn(b'"C:\\Windows\\System32\\diskpart.exe" /s "%~dp0compact.txt" > "%~dp0diskpart.log" 2>&1', batch)
        self.assertIn(b'if not "%code%"=="0" "C:\\Windows\\System32\\PING.EXE" -n 17 127.0.0.1 > nul', batch)
        self.assertIn(b'if not "%code%"=="0" "C:\\Windows\\System32\\diskpart.exe" /s "%~dp0detach.txt"', batch)
        for line in batch.decode("ascii").splitlines():
            if line and not line.startswith(("rem ", "@echo", "set ", "exit ")):
                self.assertRegex(line, r'^(if not "%code%"=="0" )?"C:\\Windows\\System32\\', line)
        self.assertEqual((report["before"]["disk_bytes"], report["after"]["disk_bytes"]), (4096, 1024))
        self.assertIn("successfully compacted", report["said"])
        # its own folder, gone afterwards
        folder = self.calls[2][1].parent
        self.assertEqual(folder.parent, self.base / "work" / "compact")
        self.assertFalse(folder.exists())

    def test_each_compaction_writes_its_own_folder_and_one_runs_at_a_time(self):
        self.run_compact()
        self.run_compact()
        first, second = (call[1].parent for call in self.calls if call[0] == "elevate")
        self.assertNotEqual(first, second)
        self.calls.clear()
        with exclusive_file(self.base / "compact.lock"):        # another window is compacting
            with self.assertRaisesRegex(compact.CompactError, "Another MetaPool window is compacting"):
                self.run_compact(shutdown=lambda wsl: self.fail("nothing is stopped"))
        self.assertEqual(self.calls, [])
        self.run_compact()                                      # and afterwards it runs again

    def test_nothing_is_compacted_while_the_disk_is_held(self):
        clock = Clock()
        with self.assertRaisesRegex(compact.CompactError, "still holds"):
            compact.compact(self.disk, workdir=self.base / "w", shutdown=lambda wsl: None, held=lambda disk: True,
                            itself=lambda disk: self.fail("nothing is compacted"),
                            elevate=lambda batch: self.fail("nothing is elevated"), short=lambda path: None,
                            sleep=clock.sleep, clock=clock, wait_seconds=5, system=SYSTEM,
                            lock=self.base / "compact.lock")
        self.assertEqual([path.name for path in (self.base / "w").iterdir()], ["compact.log"])      # only the line
        # held for a moment after the shutdown: waited for, then compacted
        answers = iter([True, True, False])
        self.run_compact(held=lambda disk: next(answers))
        self.assertIn("elevate", [call[0] for call in self.calls])

    def test_refused_rights_and_a_failed_diskpart_say_so(self):
        def refuse(batch):
            raise compact.CompactError(compact.REFUSED)
        with self.assertRaisesRegex(compact.CompactError, "not given"):
            self.run_compact(elevate=refuse)
        with self.assertRaisesRegex(compact.CompactError, "exit code 2.*The file is in use"):
            self.run_compact(elevate=self.elevate(code=2, said="Virtual Disk Service error:\r\nThe file is in use.",
                                                  shrink=False))
        self.assertEqual([path.name for path in (self.base / "work" / "compact").iterdir()], ["compact.log"])  # each folder went

    def test_a_failed_compaction_must_leave_the_disk_free(self):
        # diskpart failed and Windows lets go of the file a moment later: the failure itself is reported
        answers = iter([False, True, True, False])          # before; then after the batch, until detached
        with self.assertRaisesRegex(compact.CompactError, "the disk is as it was"):
            self.run_compact(held=lambda disk: next(answers), elevate=self.elevate(code=5, shrink=False))
        # it stays held: the disk may still be attached, and the window says how to detach it
        held = iter([False])
        with self.assertRaisesRegex(compact.CompactError, "may still be attached.*Detach VHD"):
            self.run_compact(held=lambda disk: next(held, True), elevate=self.elevate(code=5, shrink=False),
                             detach_seconds=3)

    def test_a_path_diskpart_cannot_read_is_named_in_latin(self):
        folder = self.base / "Données"
        folder.mkdir()
        self.disk = folder / "ext4.vhdx"
        self.disk.write_bytes(b"\0" * 2048)
        # the short (8.3) name when the volume keeps one
        self.run_compact(short=lambda path: "C:\\DISK~1\\ext4.vhdx")
        self.assertIn('file="C:\\DISK~1\\ext4.vhdx"', self.calls[-1][1])
        # else a junction with a Latin name to the disk's folder, removed afterwards
        made = []

        def junction(target, link):
            made.append((target, link))
            Path(link).mkdir()

        self.calls.clear()
        self.run_compact(junction=junction)
        target, link = made[0]
        self.assertEqual(target, str(folder))
        self.assertTrue(Path(link).name.startswith("compact-") and Path(link).parent == self.base / "links")
        self.assertIn(f'file="{Path(link) / "ext4.vhdx"}"', self.calls[-1][1])
        self.assertFalse(Path(link).exists())

        def broken(target, link):
            raise OSError("no junctions here")

        self.calls.clear()
        with self.assertRaisesRegex(compact.CompactError, "by hand"):
            self.run_compact(junction=broken)
        self.assertEqual([call[0] for call in self.calls], ["shutdown", "itself"])      # diskpart was never started

    def test_scripts_refuse_what_diskpart_would_misread(self):
        for path in ('C:\\a"b\\ext4.vhdx', "C:\\a\r\nexit\\ext4.vhdx", "C:\\Données\\ext4.vhdx", ""):
            with self.subTest(path=path):
                with self.assertRaises(compact.CompactError):
                    compact.scripts(path)
        for system in ("C:\\Win&dows\\System32", "C:\\Windows\\System32\"", "C:\\Système32", ""):
            with self.subTest(system=system):
                with self.assertRaises(compact.CompactError):
                    compact.batch(system)

    def test_the_registered_disk_of_the_distribution(self):
        entries = [{"DistributionName": "Ubuntu", "BasePath": str(self.base / "other")},
                   {"DistributionName": "MetaPool-Ubuntu-24.04", "BasePath": "\\\\?\\" + str(self.disk.parent)}]
        self.assertEqual(compact.registered_disk("MetaPool-Ubuntu-24.04", entries=entries), self.disk)
        self.assertIsNone(compact.registered_disk("Missing", entries=entries))
        entries[1]["VhdFileName"] = "other.vhdx"
        self.assertIsNone(compact.registered_disk("MetaPool-Ubuntu-24.04", entries=entries))

    @unittest.skipUnless(os.name == "nt", "the registry is Windows'")
    def test_a_registration_that_cannot_be_read_whole_names_no_disk(self):
        """The name of the disk's file could not be read, and `ext4.vhdx` beside it, an older disk's, was taken for it."""
        import winreg

        class Key:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

        def subkeys(_, index):
            if index:
                raise OSError("no more")
            return "{one}"

        def value(_, name, missing=PermissionError):
            if name == "VhdFileName":
                raise missing(name)
            return {"DistributionName": "MetaPool-Ubuntu-24.04", "BasePath": str(self.disk.parent)}[name], 1
        with patch.object(winreg, "OpenKey", lambda *_: Key()), patch.object(winreg, "EnumKey", subkeys):
            with patch.object(winreg, "QueryValueEx", value):
                self.assertEqual(compact._registry_entries(), [])
                self.assertIsNone(compact.registered_disk("MetaPool-Ubuntu-24.04"))
            with patch.object(winreg, "QueryValueEx", lambda key, name: value(key, name, FileNotFoundError)):
                self.assertEqual(compact.registered_disk("MetaPool-Ubuntu-24.04"), self.disk)     # the usual one: no name of its own

    def test_the_system_folder_is_windows_own(self):
        import os
        folder = compact.system_folder()
        if os.name == "nt":
            self.assertTrue(Path(folder, "diskpart.exe").is_file() and Path(folder, "cmd.exe").is_file(), folder)
        compact.batch(folder)                                   # a name the batch can hold


if __name__ == "__main__":
    unittest.main()
