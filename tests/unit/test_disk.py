"""What an analysis can really write, and the guard that stops it before the disk fills."""
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from metapool.platform import disk
from metapool.platform.disk import FLOOR, GIB, DiskGuard, Room, low_space_message


def usage(free_by_path):
    """shutil.disk_usage that answers `free` by which of the given folders a path is in."""
    def answer(path):
        path = Path(path).resolve()
        for folder, free in free_by_path.items():
            if path == folder.resolve() or folder.resolve() in path.parents:
                return SimpleNamespace(total=0, used=0, free=free)
        raise AssertionError(f"unexpected path {path}")
    return answer


class RoomTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.linux = self.root / "linux"
        self.windows = self.root / "windows"
        self.linux.mkdir()
        self.windows.mkdir()
        self.vhdx = self.windows / "ext4.vhdx"
        self.vhdx.write_bytes(b"")

    def tearDown(self):
        self.temporary.cleanup()

    def test_outside_wsl_the_room_is_the_file_systems_own(self):
        with patch.object(disk.shutil, "disk_usage", usage({self.linux: 50 * GIB})):
            found = disk.room(self.linux / "work" / "not-yet", disk_file=lambda: None)
        self.assertEqual(found, Room(50 * GIB, 50 * GIB))
        self.assertEqual(found.where(), "")

    def test_inside_wsl_the_windows_drive_under_the_linux_disk_bounds_it(self):
        # Linux says that 936 GiB are free on its 1 TB virtual disk, the drive under
        # ext4.vhdx has 101 GiB. Only the 101 can be written.
        answers = usage({self.linux: 936 * GIB, self.windows: 101 * GIB})
        with patch.object(disk.shutil, "disk_usage", answers), \
                patch.object(disk, "_on_linux_disk", return_value=True):
            found = disk.room(self.linux, disk_file=lambda: self.vhdx)
        self.assertEqual((found.free, found.linux, found.windows), (101 * GIB, 936 * GIB, 101 * GIB))
        self.assertTrue(found.windows_limits)
        self.assertIn("which holds MetaPool's Linux disk", found.where())
        self.assertIn("compacted", found.where())

    def test_a_drive_with_more_room_than_linux_does_not_limit(self):
        answers = usage({self.linux: 30 * GIB, self.windows: 900 * GIB})
        with patch.object(disk.shutil, "disk_usage", answers), \
                patch.object(disk, "_on_linux_disk", return_value=True):
            found = disk.room(self.linux, disk_file=lambda: self.vhdx)
        self.assertEqual(found.free, 30 * GIB)
        self.assertFalse(found.windows_limits)
        self.assertEqual(found.where(), "")

    def test_a_folder_on_a_windows_mount_is_not_bounded_by_the_linux_disks_drive(self):
        # /mnt/<letter> is the Windows drive itself: Linux's own answer is already its free space
        answers = usage({self.linux: 30 * GIB, self.windows: 1 * GIB})
        with patch.object(disk.shutil, "disk_usage", answers), \
                patch.object(disk, "_on_linux_disk", return_value=False):
            found = disk.room(self.linux, disk_file=lambda: self.vhdx)
        self.assertEqual(found, Room(30 * GIB, 30 * GIB))

    def test_planning_counts_the_blocks_the_linux_disk_already_holds(self):
        # blocks the disk file holds and Linux no longer uses are written again
        # without the file growing; the levels groups plan with them. The guard does not.
        disk_type = type(self.vhdx)

        class Held(disk_type):
            size, blocks = 200 * GIB, 200 * GIB // 512

            def stat(self, *args, **kwargs):
                return SimpleNamespace(st_size=self.size, st_blocks=self.blocks)

        held = Held(self.vhdx)

        def answers(path):
            path = Path(path).resolve()
            if path == self.windows.resolve() or self.windows.resolve() in path.parents:
                return SimpleNamespace(total=0, used=0, free=10 * GIB)
            return SimpleNamespace(total=0, used=150 * GIB, free=900 * GIB)

        with patch.object(disk.shutil, "disk_usage", answers), \
                patch.object(disk, "_on_linux_disk", return_value=True):
            found = disk.planning_room(self.linux, disk_file=lambda: held)
            self.assertEqual((found.free, found.linux, found.windows), (60 * GIB, 900 * GIB, 60 * GIB))
            self.assertEqual(disk.room(self.linux, disk_file=lambda: held).free, 10 * GIB)
            # a sparse file holds only what it has blocks for
            Held.blocks = 160 * GIB // 512
            self.assertEqual(disk.planning_room(self.linux, disk_file=lambda: held).free, 20 * GIB)
            # a file smaller than what Linux uses holds nothing to reuse
            Held.size = Held.blocks = 0
            self.assertEqual(disk.planning_room(self.linux, disk_file=lambda: held).free, 10 * GIB)
            # not on WSL's own disk: Linux's own answer, as room()
            with patch.object(disk, "_on_linux_disk", return_value=False):
                self.assertEqual(disk.planning_room(self.linux, disk_file=lambda: held), Room(900 * GIB, 900 * GIB))

    def test_the_drive_letter_is_read_from_the_mount(self):
        self.assertEqual(disk._drive(Path("/mnt/g/MetaPool/wsl/ext4.vhdx")), "G:")
        self.assertEqual(disk._drive(Path("/data/wsl/ext4.vhdx")), str(Path("/data/wsl")))
        # the drive of the window's copy of the results, compared with the Linux disk's
        self.assertEqual(disk.drive_of(Path("/mnt/g/MetaPool/work/wsl-client/runtime")), "G:")
        self.assertEqual(disk.drive_of("/mnt/c/x"), "C:")
        self.assertEqual(disk.drive_of("/mnt/g"), "G:")                  # the drive's root
        for other in ("/home/metapool/runs", "/mnt/wsl/x", "/mnt", "mnt/g/x", "/data/mnt/g/x"):
            self.assertIsNone(disk.drive_of(Path(other)), other)

    def test_the_registry_entry_of_this_system_is_found(self):
        text = ("\r\nHKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\Lxss\r\n"
                "    DefaultDistribution    REG_SZ    {1}\r\n\r\n"
                "HKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\Lxss\\{1}\r\n"
                "    BasePath    REG_SZ    C:\\Users\\x\\AppData\\Local\\Packages\\Ubuntu\\LocalState\r\n"
                "    DistributionName    REG_SZ    Ubuntu\r\n\r\n"
                "HKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\Lxss\\{2}\r\n"
                "    BasePath    REG_SZ    \\\\?\\G:\\MetaPool\\wsl\r\n"
                "    DistributionName    REG_SZ    MetaPool-Ubuntu-24.04\r\n"
                "    VhdFileName    REG_SZ    ext4.vhdx\r\n")
        self.assertEqual(disk._registered(text, "MetaPool-Ubuntu-24.04"), ("G:\\MetaPool\\wsl", "ext4.vhdx"))
        self.assertEqual(disk._registered(text, "Ubuntu")[0], "C:\\Users\\x\\AppData\\Local\\Packages\\Ubuntu\\LocalState")
        self.assertEqual(disk._registered(text, "Debian"), (None, "ext4.vhdx"))

    def test_a_folder_named_in_any_language_of_windows_is_found(self):
        # only UTF-8, cp866 and cp1251 were tried: a folder with a Chinese or German name was not found
        for encoding, folder in (("utf-8", "Базы"), ("cp866", "Базы"), ("gbk", "数据库"), ("cp950", "資料庫"),
                                 ("cp932", "データ"), ("cp949", "자료"), ("cp850", "Größe"), ("cp857", "Çalışma"),
                                 ("cp852", "Źródła"), ("ascii", "plain")):
            text = ("HKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\Lxss\\{1}\r\n"
                    f"    BasePath    REG_SZ    E:\\{folder}\\wsl\r\n"
                    "    DistributionName    REG_SZ    MetaPool-Ubuntu-24.04\r\n")
            asked = []

            def exists(base, file_name):
                asked.append(base)
                return self.vhdx if base == f"E:\\{folder}\\wsl" else None
            with self.subTest(encoding), patch.object(disk, "in_wsl", lambda: True), \
                    patch.object(disk, "_from_windows", exists), \
                    patch.dict(disk.os.environ, {"WSL_DISTRO_NAME": "MetaPool-Ubuntu-24.04", "METAPOOL_LINUX_DISK": ""}), \
                    patch.object(disk.subprocess, "run", lambda *_, **__: SimpleNamespace(stdout=text.encode(encoding))):
                self.assertEqual(disk._find_disk_file(), self.vhdx)
                self.assertEqual(len(asked), len(set(asked)))       # one reading is looked for once
        with patch.object(disk, "in_wsl", lambda: True), patch.object(disk, "_from_windows", exists), \
                patch.dict(disk.os.environ, {"WSL_DISTRO_NAME": "Debian", "METAPOOL_LINUX_DISK": ""}), \
                patch.object(disk.subprocess, "run", lambda *_, **__: SimpleNamespace(stdout=text.encode())):
            self.assertIsNone(disk._find_disk_file())

    def test_the_message_names_the_room_and_the_floor(self):
        message = low_space_message(Room(int(2.5 * GIB), 900 * GIB, int(2.5 * GIB), "G:"))
        self.assertIn("only 2.5 GiB can still be written on drive G:", message)
        self.assertIn(f"stops below {FLOOR / GIB:.1f} GiB", message)
        self.assertIn("resume", message)


class GuardTests(unittest.TestCase):
    def test_the_guard_stops_the_job_once_below_the_floor(self):
        rooms = iter([Room(100 * GIB, 100 * GIB), Room(10 * GIB, 10 * GIB), Room(3 * GIB, 3 * GIB)])
        last = Room(3 * GIB, 3 * GIB)
        stopped = threading.Event()
        calls = []

        def stop():
            calls.append(time.monotonic())
            stopped.set()

        guard = DiskGuard([Path(".")], stop, every=0.01, measure=lambda path: next(rooms, last)).start()
        try:
            self.assertTrue(stopped.wait(60))
        finally:
            guard.close()
        time.sleep(0.05)
        self.assertEqual(len(calls), 1)               # once, then it is done
        self.assertEqual(guard.low.free, 3 * GIB)

    def test_the_least_room_of_its_paths_counts(self):
        stopped = threading.Event()
        rooms = {Path("work"): Room(50 * GIB, 50 * GIB), Path("run"): Room(1 * GIB, 1 * GIB)}
        guard = DiskGuard(list(rooms), stopped.set, every=0.01, measure=rooms.__getitem__).start()
        try:
            self.assertTrue(stopped.wait(60))
        finally:
            guard.close()
        self.assertEqual(guard.low.free, 1 * GIB)

    def test_a_path_that_cannot_be_measured_does_not_hide_a_full_disk(self):
        stopped = threading.Event()
        full, unreadable = Path("work"), Path("gone")

        def measure(path):
            if path == unreadable:
                raise OSError("the folder is not there")
            return Room(1 * GIB, 1 * GIB)

        guard = DiskGuard([unreadable, full], stopped.set, every=0.01, measure=measure).start()
        try:
            self.assertTrue(stopped.wait(60))
        finally:
            guard.close()
        self.assertEqual(guard.low.free, 1 * GIB)

    def test_with_room_the_guard_never_stops_and_closes_at_once(self):
        stopped = threading.Event()
        guard = DiskGuard([Path(".")], stopped.set, every=0.01,
                          measure=lambda path: Room(FLOOR, FLOOR)).start()   # exactly the floor is enough
        time.sleep(0.1)
        guard.close()
        self.assertFalse(stopped.is_set())
        self.assertIsNone(guard.low)
        self.assertFalse(guard._thread.is_alive())

    def test_a_guard_closed_while_it_measured_stops_nothing(self):
        # a measurement that stalled past the end of its job came back
        # low and stopped the next job of the same controller.
        measuring, release, stops = threading.Event(), threading.Event(), []

        def measure(path):
            measuring.set()
            release.wait(60)
            return Room(0, 0)

        guard = DiskGuard([Path(".")], lambda: stops.append(1), every=0.01, measure=measure).start()
        self.assertTrue(measuring.wait(60))
        threading.Timer(0.2, release.set).start()
        guard.close()                    # the job is over; the stalled answer comes after
        self.assertEqual((stops, guard.low), ([], None))

    def test_a_path_that_cannot_be_asked_is_skipped_not_fatal(self):
        stopped = threading.Event()
        answers = iter([OSError("replaced"), Room(1 * GIB, 1 * GIB)])

        def measure(path):
            answer = next(answers, Room(1 * GIB, 1 * GIB))
            if isinstance(answer, Exception):
                raise answer
            return answer

        guard = DiskGuard([Path(".")], stopped.set, every=0.01, measure=measure).start()
        try:
            self.assertTrue(stopped.wait(60))
        finally:
            guard.close()


if __name__ == "__main__":
    unittest.main()
