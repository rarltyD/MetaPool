"""A portable disk made on another PC under another Windows user (scripts/portable_disk.py and
install_new_pc.add_access).

WSL leaves its ext4.vhdx to the user who made it and the Administrators group (a disk as WSL makes it:
O:<user>G:<user>D:PAI(A;;FA;;;<user>)(A;;FA;;;BA)), so another user's WSL is refused the file. Here a temporary
file gets an access list with SYSTEM only (refuse_myself): this user stays its owner, so it may still read and
change the list without administrator rights, but not open the data, which is the refusal WSL meets."""
import ctypes
import json
import os
from pathlib import Path, PureWindowsPath
import re
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import patient_folders  # noqa: F401  (a folder that another program looks into is deleted a moment later)

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
import install_new_pc  # noqa: E402
import portable_disk as disk  # noqa: E402

WINDOWS = os.name == "nt"
FOREIGN = "S-1-5-21-1000000001-1000000002-1000000003-1001"  # a user of another PC: unknown here


def icacls(path, *arguments):
    command = [disk.grant_command(Path(path), FOREIGN)[0], str(path), *arguments]
    subprocess.run(command, check=True, capture_output=True, stdin=subprocess.DEVNULL)


def refuse_myself(path):
    """The access list of a disk from another user, as far as this user is concerned. SYSTEM only, not the
    Administrators group of the real disks: GitHub's Windows runner is an administrator with UAC off, and would
    open a file of the Administrators group. The list is written whole, not by icacls: there it leaves the entries
    a temporary folder gives its files (Python makes the folder for its owner, the administrators and SYSTEM)."""
    advapi, kernel = (ctypes.WinDLL(name, use_last_error=True) for name in ("advapi32", "kernel32"))
    read = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    read.argtypes = (ctypes.c_wchar_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p)
    advapi.SetFileSecurityW.argtypes = (ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_void_p)
    kernel.LocalFree.argtypes = (ctypes.c_void_p,)
    listed = ctypes.c_void_p()
    if not read("D:P(A;;FA;;;SY)", 1, ctypes.byref(listed), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not advapi.SetFileSecurityW(str(path), 0x80000004, listed):       # the access list, and nothing inherited
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.LocalFree(listed)


def in_list(sid: str) -> str:
    """The account as Windows writes it in an access list: the built-in Administrator has a short name there."""
    return "LA" if re.fullmatch(r"S-1-5-21-\d+-\d+-\d+-500", sid) else sid


@unittest.skipUnless(WINDOWS, "Windows access lists")
class DiskAccessTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)
        self.vhdx = self.root / "ext4.vhdx"
        self.vhdx.write_bytes(b"not really a disk")
        self.name, self.sid = disk.current_user()

    def tearDown(self):
        icacls(self.vhdx, "/grant", f"*{self.sid}:F")  # the owner may always change the list back
        self.folder.cleanup()

    def test_the_user_is_the_one_whoami_names(self):
        whoami = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "whoami.exe"
        output = subprocess.run([str(whoami), "/user", "/fo", "csv", "/nh"], capture_output=True, check=True).stdout
        self.assertEqual(re.search(rb"S-1-[0-9-]+", output).group().decode(), self.sid)
        self.assertTrue(self.name.endswith("\\" + os.environ["USERNAME"]))

    def test_can_open_is_false_only_when_windows_refuses_access(self):
        self.assertIs(disk.can_open(self.vhdx), True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.restype = ctypes.c_void_p
        kernel.CreateFileW.argtypes = (ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                                       ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p)
        kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
        handle = kernel.CreateFileW(str(self.vhdx), disk.GENERIC_READ, 0, None, 3, 0x80, None)  # no sharing
        try:
            self.assertIsNone(disk.can_open(self.vhdx))  # in use (as by this PC's WSL): not a refusal
        finally:
            kernel.CloseHandle(handle)
        refuse_myself(self.vhdx)
        self.assertIs(disk.can_open(self.vhdx), False)
        with self.assertRaises(FileNotFoundError):
            disk.can_open(self.root / "missing" / "ext4.vhdx")

    def test_grant_access_adds_one_entry_and_keeps_the_others(self):
        refuse_myself(self.vhdx)
        before = disk.security_descriptor(self.vhdx)
        self.assertIn("D:P", before)
        self.assertIn("(A;;FA;;;SY)", before)
        self.assertNotIn(f";{in_list(self.sid)})", before)
        entry = disk.grant_access(self.vhdx, self.sid)
        self.assertEqual(entry["exit_code"], 0, entry)
        self.assertIs(disk.can_open(self.vhdx), True)
        after = disk.security_descriptor(self.vhdx)
        self.assertEqual(after.split("G:")[0], before.split("G:")[0])  # the owner stays
        self.assertIn("D:P", after)  # still not inherited from the folder
        self.assertIn("(A;;FA;;;SY)", after)
        self.assertIn(f"(A;;FA;;;{in_list(self.sid)})", after)

    def test_the_kind_of_rights_is_read(self):
        self.assertIsInstance(disk.elevated_by_uac(), bool)

class GrantArgumentTests(unittest.TestCase):
    def test_only_a_disk_file_and_a_sid_reach_icacls(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(disk.subprocess, "run") as run:
            vhdx, notes = Path(folder) / "ext4.vhdx", Path(folder) / "notes.txt"
            vhdx.write_bytes(b"x")
            notes.write_bytes(b"x")
            for path, sid in ((notes, FOREIGN), (Path(folder) / "missing" / "ext4.vhdx", FOREIGN),
                              (vhdx, FOREIGN + " /t"), (vhdx, "S-1-5-21-1&del"), (vhdx, "*S-1-1-0")):
                with self.subTest(path=path.name, sid=sid), self.assertRaises(ValueError):
                    disk.grant_access(path, sid)
        run.assert_not_called()

    def test_the_command_run_as_administrator(self):
        argv = disk.grant_command(Path(r"G:\MetaPool\wsl\EXT4.VHDX"), FOREIGN)
        self.assertEqual(argv[0], str(disk.system_folder() / "icacls.exe"))
        self.assertTrue(argv[0].lower().endswith(os.sep + "system32" + os.sep + "icacls.exe")
                        or argv[0].endswith("/System32/icacls.exe"))
        self.assertTrue(PureWindowsPath(argv[0]).is_absolute())  # not looked up on PATH
        self.assertEqual(argv[1:], [str(Path(r"G:\MetaPool\wsl\EXT4.VHDX")), "/grant", f"*{FOREIGN}:F"])
        with self.assertRaises(ValueError):
            disk.grant_command(Path(r"G:\MetaPool\wsl\other.vhdx"), FOREIGN)

    @unittest.skipUnless(WINDOWS, "Windows' own system folder")
    def test_icacls_does_not_follow_the_environment(self):
        # SystemRoot can be changed by the program that started the installer
        real = disk.grant_command(Path(r"G:\MetaPool\wsl\ext4.vhdx"), FOREIGN)[0]
        with mock.patch.dict(os.environ, {"SystemRoot": r"C:\Elsewhere", "windir": r"C:\Elsewhere"}):
            self.assertEqual(disk.grant_command(Path(r"G:\MetaPool\wsl\ext4.vhdx"), FOREIGN)[0], real)
        self.assertTrue(Path(real).is_file())

    def test_the_printed_command_is_literal_in_powershell(self):
        line = disk.powershell_command([r"C:\Windows\System32\icacls.exe", r"G:\R&D's disk\ext4.vhdx", "/grant",
                                        f"*{FOREIGN}:F"])
        self.assertEqual(line, rf"& 'C:\Windows\System32\icacls.exe' 'G:\R&D''s disk\ext4.vhdx' '/grant' '*{FOREIGN}:F'")


class AddAccessTests(unittest.TestCase):
    """The installer's side: it asks, runs the helper as administrator and checks the result itself."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.log = Path(self.folder.name)
        self.vhdx = Path(r"G:\MetaPool\wsl\ext4.vhdx")
        self.user = mock.patch.object(disk, "current_user", return_value=("PC2\\someone", FOREIGN))
        self.user.start()
        self.quiet = mock.patch.object(install_new_pc, "say")
        self.said = self.quiet.start()

    def tearDown(self):
        self.user.stop()
        self.quiet.stop()
        self.folder.cleanup()

    def add(self, yes=False, answer="YES", elevated=0, open_after=True):
        def run_elevated(executable, arguments, **_):
            if isinstance(elevated, Exception):
                raise elevated
            return elevated
        summary = {}
        with mock.patch("builtins.input", return_value=answer) as asked, \
                mock.patch.object(disk, "run_elevated", side_effect=run_elevated) as runner, \
                mock.patch.object(disk, "can_open", return_value=open_after):
            try:
                install_new_pc.add_access(SimpleNamespace(yes=yes), self.vhdx, self.log, summary)
                error = None
            except install_new_pc.InstallError as raised:
                error = str(raised)
        return summary, error, asked, runner

    def test_yes_adds_the_access_as_administrator_and_checks_it(self):
        summary, error, asked, runner = self.add()
        self.assertIsNone(error)
        asked.assert_called_once()
        executable, arguments = runner.call_args.args
        # only icacls runs with administrator rights, so Windows' window names a Microsoft program
        self.assertEqual([executable, *arguments], disk.grant_command(self.vhdx, FOREIGN))
        self.assertTrue(summary["disk_access"]["added"])
        logged = json.loads((self.log / "02-add-access.json").read_text(encoding="utf-8"))
        self.assertEqual((logged["exit_code"], logged["as_administrator"]), (0, True))
        said = " ".join(call.args[0] for call in self.said.call_args_list)
        self.assertIn("first PC's user keeps its access", said)
        self.assertIn("names icacls (Microsoft Windows)", said)

    def test_without_yes_nothing_is_changed(self):
        summary, error, _, runner = self.add(answer="no")
        self.assertIn("the disk and this PC's WSL are unchanged", error)
        self.assertIn(f"in PowerShell: & '", error)  # what an administrator can run by hand
        self.assertIn(f"'/grant' '*{FOREIGN}:F'", error)
        runner.assert_not_called()

    def test_the_yes_option_does_not_ask(self):
        _, error, asked, runner = self.add(yes=True, answer="no")
        self.assertIsNone(error)
        asked.assert_not_called()
        runner.assert_called_once()

    def test_a_declined_prompt_is_said(self):
        _, error, _, _ = self.add(elevated=PermissionError("declined"))
        self.assertIn("its window was declined or closed", error)
        self.assertIn("the disk is unchanged", error)

    def test_an_access_still_refused_is_said(self):
        for elevated, open_after in ((5, True), (0, False)):
            with self.subTest(exit_code=elevated, open_after=open_after):
                summary, error, _, _ = self.add(elevated=elevated, open_after=open_after)
                self.assertIn("The access was not added", error)
                self.assertNotIn("added", summary["disk_access"])

    def test_attach_does_not_run_as_administrator(self):
        # «as administrator» the disk would open through the Administrators group, unlike in MetaPool's window
        with mock.patch.object(disk, "elevated_by_uac", return_value=True), \
                mock.patch.object(disk, "find_disk") as found, mock.patch.object(disk, "can_open") as opened:
            with self.assertRaisesRegex(install_new_pc.InstallError, "started «as administrator».*double-clicking"):
                install_new_pc.attach(SimpleNamespace(attach=str(self.vhdx)), None, self.log, {})
        found.assert_not_called()
        opened.assert_not_called()

    def test_attach_checks_the_access_before_anything_else(self):
        for access, expected in ((False, 1), (True, 0), (None, 0)):
            with self.subTest(access=access), \
                    mock.patch.object(disk, "elevated_by_uac", return_value=False), \
                    mock.patch.object(disk, "find_disk", return_value=self.vhdx), \
                    mock.patch.object(disk, "can_open", return_value=access), \
                    mock.patch.object(install_new_pc, "add_access") as added, \
                    mock.patch.object(disk, "registered_systems", side_effect=RuntimeError("stop here")):
                summary = {}
                with self.assertRaisesRegex(RuntimeError, "stop here"):
                    install_new_pc.attach(SimpleNamespace(attach=str(self.vhdx)), None, self.log, summary)
                self.assertEqual(added.call_count, expected)
                self.assertEqual(summary["disk_open"], {False: "refused", True: "yes", None: "in use"}[access])


if __name__ == "__main__":
    unittest.main()
