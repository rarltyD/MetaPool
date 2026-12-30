"""An analysis in turns keeps each turn only in the folder it was saved to.

The folder is saved whole (every file of the results, Greedy's audit files too), read again and
found equal to the job's certificate as the window's verified receipt pins it, and only then is the
window's copy deleted. A folder that is not a whole copy, a stop, or a copy other than the verified
one deletes nothing; a move cut short goes on when asked again; the turn then opens from its folder
and is never exported again."""
import copy
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from metapool.core.winpaths import io_path
from metapool.engines.kaiju.registry import sha256_file
from metapool.platform import wsl_client
from metapool.platform.process import ProcessCancelled
from metapool.results import folder as folder_module
from metapool.platform.wsl_client import (COMMIT, MOVED_COPY_MESSAGE, WslClientError, WslJobController,
                                          move_window_copy, verify_moved_copy)
from metapool.results.folder import (SavedCopyError, folder_bytes, is_saved_folder, save_results_folder,
                                     saved_name, verify_saved_folder)

from test_wsl_client import WorkspaceTestDirectory, bundle, write_json

RUN = "tiny-job"
NATIVE = "/root/metapool-wsl-runtime-v1/runs/" + RUN + "/results"
PINS = dict(runtime_id="tiny-runtime", linux_root="/root/metapool-wsl-runtime-v1", runtime_fingerprint="1" * 64,
            worker_manifest_sha256="2" * 64)
# what a Greedy job certifies beyond the layout of a saved folder, and a Kaiju folder with its chart
EXTRA = {"greedy_best_scores.jsonl": b'{"read": 1, "score": 40}\n', "greedy_coverage.jsonl": b'{"part": 1}\n',
         "kaiju/kaiju.out": b"C\tr1\t2\n", "kaiju/krona.html": b"<html>chart</html>\n"}


def greedy_bundle(root):
    """The window's copy of a finished Greedy job (test_wsl_client.bundle and EXTRA), certified."""
    receipt = bundle(root, run_id=RUN)
    certificate = json.loads((root / "results/completion.json").read_text(encoding="utf-8"))
    for name, data in EXTRA.items():
        path = root / "results" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        certificate["files"][name] = {"path": NATIVE + "/" + name, "sha256": sha256_file(path), "size_bytes": len(data)}
    write_json(root / "results/completion.json", certificate)
    inventory = {path.relative_to(root).as_posix(): {"sha256": sha256_file(path), "size_bytes": path.stat().st_size}
                 for path in root.rglob("*") if path.is_file() and path.name != "export-receipt.json"}
    receipt = {key: value for key, value in receipt.items() if key != "receipt_sha256"}
    receipt.update(inventory=inventory, completion_sha256=inventory["results/completion.json"]["sha256"])
    write_json(root / "export-receipt.json", receipt)
    receipt["receipt_sha256"] = sha256_file(root / "export-receipt.json")
    return receipt


def flip(path):
    """One byte changed, the size kept."""
    data = bytearray(path.read_bytes())
    data[0] ^= 1
    path.write_bytes(bytes(data))


def same(first, second):
    return io_path(first).resolve() == io_path(second).resolve()


class SavedFolderTests(unittest.TestCase):
    def setUp(self):
        self.workspace = WorkspaceTestDirectory()
        self.addCleanup(self.workspace.cleanup)
        base = Path(self.workspace.name)
        self.copy = base / "cache" / RUN
        self.receipt = greedy_bundle(self.copy)
        self.results = self.copy / "results"
        self.out = base / "out"
        self.out.mkdir()

    def test_where_each_file_of_the_results_goes(self):
        for relative, name in (("classification.tsv", "raw/classification.tsv"),
                               ("greedy_coverage.jsonl", "raw/greedy_coverage.jsonl"),
                               ("report/taxa.tsv", "report/taxa.tsv"), ("kaiju/kaiju.out", "kaiju/kaiju.out"),
                               ("samples/01/report/taxa.tsv", "samples/01/report/taxa.tsv"),
                               ("batch/compare_genus.tsv", "batch/compare_genus.tsv"),
                               ("report", "raw/report"), ("other/x.tsv", "raw/other/x.tsv")):
            with self.subTest(relative=relative):
                self.assertEqual(saved_name(relative), name)
        for bad in ("", "../x", "report/../../x", "a//b", "a\\b", "C:x", "./x", "x\n", "/x"):
            with self.subTest(bad=bad), self.assertRaises(SavedCopyError):
                saved_name(bad)

    def test_a_whole_save_holds_every_certified_file(self):
        layout = save_results_folder(self.results, self.out, RUN)
        whole = save_results_folder(self.results, self.out, RUN, complete=True)
        self.assertEqual(whole.name, "MetaPool_" + RUN + "_2")          # never over the first
        for name in ("raw/greedy_best_scores.jsonl", "raw/greedy_coverage.jsonl"):
            self.assertFalse((layout / name).exists(), name)            # the layout of a saved folder
            self.assertTrue((whole / name).is_file(), name)
        inventory = self.receipt["inventory"]
        results = sum(pin["size_bytes"] for name, pin in inventory.items() if name.startswith("results/"))
        self.assertEqual(verify_saved_folder(whole, inventory), results)
        with self.assertRaisesRegex(SavedCopyError, "lacks the file raw/greedy_"):
            verify_saved_folder(layout, inventory)
        # what save_results_folder checks before it saves: the files it writes
        added = sum(len(data) + 4096 for name, data in EXTRA.items() if "/" not in name)
        self.assertEqual(folder_bytes(self.results, complete=True) - folder_bytes(self.results), added)

    def test_a_whole_save_is_written_through_to_the_drive_before_its_check(self):
        # the only copy of the results is not read back from the drive's write cache alone: every
        # file written through before the first is read back (second review: the order too)
        real_fsync, real_sha = os.fsync, folder_module._sha
        for complete in (False, True):
            events = []

            def fsync(descriptor):
                events.append("fsync")
                return real_fsync(descriptor)

            def sha(path, check=None):
                events.append("read")
                return real_sha(path, check)

            with self.subTest(complete=complete), patch.object(folder_module.os, "fsync", side_effect=fsync), \
                    patch.object(folder_module, "_sha", side_effect=sha):
                saved = save_results_folder(self.results, self.out, RUN, complete=complete)
                files = len(folder_module._plan(self.results, complete=complete))
                self.assertGreater(files, 0)
                self.assertEqual(events.count("fsync"), files if complete else 0)
                self.assertEqual(events[:events.count("fsync")], ["fsync"] * events.count("fsync"))
                # each copy once, against the certificate; the certificate's own copy against its source
                self.assertEqual(events.count("read"), files + 1)
                self.assertTrue((saved / "raw/classification.tsv").is_file())

    def test_a_write_that_does_not_reach_the_drive_keeps_the_source(self):
        before = {path: path.read_bytes() for path in self.results.rglob("*") if path.is_file()}
        with patch.object(folder_module.os, "fsync", side_effect=OSError(5, "The drive did not take the write")):
            with self.assertRaises(OSError):
                save_results_folder(self.results, self.out, RUN, complete=True)
        self.assertEqual({path: path.read_bytes() for path in self.results.rglob("*") if path.is_file()}, before)
        self.assertEqual(list(self.out.iterdir()), [])             # no folder, whole or in part

    def test_stop_inside_one_large_file(self):
        # Stop is looked at between the blocks of one file, held or not
        folder = Path(self.workspace.name) / "large"
        (folder / "raw").mkdir(parents=True)
        data = bytes(range(256)) * 16                              # 4 KiB, read here in blocks of 16 bytes
        (folder / "raw/classification.tsv").write_bytes(data)
        inventory = {"results/classification.tsv": {"sha256": hashlib.sha256(data).hexdigest(),
                                                    "size_bytes": len(data)}}
        real, read = folder_module._sha_stream, []

        def counted(stream, check=None):
            class Counting:
                def read(self, size):
                    block = stream.read(size)
                    read.append(len(block))
                    return block
            return real(Counting(), check)

        def check():
            if sum(read) >= 1024:
                raise ProcessCancelled("Stopped")

        for held in (False, True):
            read.clear()
            with self.subTest(held=held), folder_module.HeldFiles() as hold, \
                    patch.multiple(folder_module, _BLOCK=16, _CHECK_EVERY=4), \
                    patch.object(folder_module, "_sha_stream", side_effect=counted):
                with self.assertRaises(ProcessCancelled):
                    verify_saved_folder(folder, inventory, check=check, hold=hold if held else None)
                self.assertGreater(sum(read), 0)
                self.assertLess(sum(read), len(data))              # stopped inside the file, not after it
        self.assertEqual(verify_saved_folder(folder, inventory), len(data))

    @unittest.skipUnless(os.name == "nt", "share modes are Windows'")
    def test_a_held_file_its_wrapper_did_not_take_is_let_go(self):
        # a descriptor that could not be wrapped is closed at once
        path = Path(self.workspace.name) / "held.bin"
        path.write_bytes(b"result\n")
        with patch.object(folder_module.io, "FileIO", side_effect=MemoryError):
            with self.assertRaises(MemoryError):
                folder_module._open_held(path)
        path.unlink()                                              # nothing holds it any more
        self.assertFalse(path.exists())

    @unittest.skipUnless(os.name == "nt", "share modes are Windows'")
    def test_a_turn_of_many_files_is_held_whole_at_once(self):
        # a turn of 64 samples has about 1,300 files, all held until its copy goes
        root = Path(self.workspace.name) / "many"
        root.mkdir()
        paths = [root / f"{number:04d}.tsv" for number in range(1400)]
        for number, path in enumerate(paths):
            path.write_bytes(b"%d\n" % number)
        with folder_module.HeldFiles() as hold:
            for number, path in enumerate(paths):
                self.assertEqual(hold.open(path, path.name).read(), b"%d\n" % number)
            hold.recheck()
            with self.assertRaises(PermissionError):
                paths[-1].unlink()
        for path in paths:
            path.unlink()                                          # every one let go

    def test_a_changed_byte_is_seen_by_the_whole_check_not_by_the_size(self):
        folder = save_results_folder(self.results, self.out, RUN, complete=True)
        flip(folder / "raw/greedy_coverage.jsonl")
        self.assertGreater(verify_saved_folder(folder, self.receipt["inventory"], full=False), 0)
        with self.assertRaisesRegex(SavedCopyError, "differs from the job's certificate in the file "
                                                    "raw/greedy_coverage.jsonl"):
            verify_saved_folder(folder, self.receipt["inventory"])
        (folder / "report/taxa.tsv").write_bytes(b"longer than before\n")
        with self.assertRaisesRegex(SavedCopyError, "report/taxa.tsv"):
            verify_saved_folder(folder, self.receipt["inventory"], full=False)
        with self.assertRaisesRegex(SavedCopyError, "saved folder is missing"):
            verify_saved_folder(self.out / "nowhere", self.receipt["inventory"])

    def test_a_stop_while_the_saved_folder_is_read(self):
        folder = save_results_folder(self.results, self.out, RUN, complete=True)
        calls = []

        def check():
            calls.append(1)
            if len(calls) == 4:
                raise ProcessCancelled("Stopped")

        with self.assertRaises(ProcessCancelled):
            verify_saved_folder(folder, self.receipt["inventory"], check=check)

    def test_a_saved_folder_is_saved_again_whole(self):
        # a turn kept only in its folder opens from it, and «Save results folder» copies it again
        folder = save_results_folder(self.results, self.out, RUN, complete=True)
        self.assertTrue(is_saved_folder(folder))
        self.assertFalse(is_saved_folder(self.results))
        again = self.out / "again"
        again.mkdir()
        second = save_results_folder(folder, again, RUN)
        self.assertGreater(verify_saved_folder(second, self.receipt["inventory"]), 0)
        self.assertEqual((second / "krona.html").read_bytes(), EXTRA["kaiju/krona.html"])
        self.assertEqual(sorted(path.name for path in second.iterdir()),
                         ["README.txt", "kaiju", "krona.html", "raw", "report"])
        self.assertEqual(folder_bytes(folder, complete=True), folder_bytes(folder))


class MoveTests(unittest.TestCase):
    def setUp(self):
        self.workspace = WorkspaceTestDirectory()
        self.addCleanup(self.workspace.cleanup)
        base = Path(self.workspace.name)
        self.cache = base / "cache"
        self.copy = self.cache / RUN
        self.receipt = greedy_bundle(self.copy)
        write_json(self.cache / "receipts" / (RUN + ".json"), {"receipt": "the window's receipt of its copy"})
        self.out = base / "out"
        self.out.mkdir()
        self.record = self.cache / "moved" / RUN

    def save(self, *, complete=True):
        return save_results_folder(self.copy / "results", self.out, RUN, complete=complete)

    def move(self, folder, **changes):
        arguments = dict(PINS, receipt_sha256=self.receipt["receipt_sha256"])
        arguments.update(changes)
        return move_window_copy(self.cache, RUN, folder, **arguments)

    def verify(self, **changes):
        return verify_moved_copy(self.record, run_id=RUN, **dict(PINS, **changes))

    def untouched(self):
        self.assertEqual(sha256_file(self.copy / "export-receipt.json"), self.receipt["receipt_sha256"])
        self.assertTrue((self.copy / "results/classification.tsv").is_file())
        self.assertTrue((self.cache / "receipts" / (RUN + ".json")).is_file())
        self.assertFalse(self.record.exists())
        moved = self.cache / "moved"
        self.assertEqual(list(moved.iterdir()) if moved.exists() else [], [])    # no half-made record

    def test_a_whole_save_is_read_again_then_the_windows_copy_goes(self):
        folder = self.save()
        size = sum(path.stat().st_size for path in self.copy.rglob("*") if path.is_file())
        answer = self.move(folder)
        self.assertTrue(same(answer["folder"], folder))
        self.assertEqual(answer["freed_bytes"], size)
        self.assertFalse(self.copy.exists())
        self.assertEqual(sorted(path.name for path in self.cache.iterdir()), ["moved", "receipts"])
        self.assertEqual(list((self.cache / "receipts").iterdir()), [])
        self.assertEqual(sorted(path.name for path in self.record.iterdir()),
                         ["export-receipt.json", "manifest.json", "moved.json", "state.json"])
        details = self.verify()
        self.assertEqual(details["native_state"]["state"], "completed")
        self.assertEqual(details["receipt_sha256"], self.receipt["receipt_sha256"])
        self.assertTrue(same(details["folder"], folder))
        # asked again (its answer lost): checked in its folder, nothing more to free
        self.assertEqual(self.move(folder)["freed_bytes"], 0)
        self.assertTrue(self.record.is_dir())

    def test_a_folder_among_the_windows_copies_deletes_nothing(self):
        # saved into the window's copy itself, or beside it in the window's cache: it would go with them
        for parent in (self.copy, self.cache):
            folder = save_results_folder(self.copy / "results", parent, RUN, complete=True)
            with self.assertRaisesRegex(WslClientError, "inside the window's own copies"):
                self.move(folder)
            self.untouched()
            self.assertTrue((folder / "raw/classification.tsv").is_file())

    def test_a_save_in_the_layout_alone_deletes_nothing(self):
        # Greedy's audit files are certified but not in the layout of a saved folder
        with self.assertRaisesRegex(SavedCopyError, "lacks the file raw/greedy_"):
            self.move(self.save(complete=False))
        self.untouched()

    def test_a_saved_file_changed_in_one_byte_deletes_nothing(self):
        folder = self.save()
        flip(folder / "raw/classification.tsv")
        with self.assertRaisesRegex(SavedCopyError, "differs from the job's certificate in the file "
                                                    "raw/classification.tsv"):
            self.move(folder)
        self.untouched()

    def test_a_window_copy_other_than_the_verified_one_deletes_nothing(self):
        folder = self.save()
        with self.assertRaisesRegex(WslClientError, "differs from its verified receipt; nothing was deleted"):
            self.move(folder, receipt_sha256="0" * 64)
        with self.assertRaises(WslClientError):
            self.move(folder, receipt_sha256="")
        with self.assertRaisesRegex(WslClientError, "execution environment"):
            self.move(folder, runtime_fingerprint="9" * 64)
        self.untouched()

    def test_a_stop_while_the_folder_is_read_deletes_nothing(self):
        folder = self.save()
        calls = []

        def check():
            calls.append(1)
            if len(calls) == 3:
                raise ProcessCancelled("Stopped")

        with self.assertRaises(ProcessCancelled):
            self.move(folder, check=check)
        self.untouched()

    def test_a_move_cut_short_before_the_copy_goes_is_made_again(self):
        folder = self.save()
        with patch.object(wsl_client, "with_lock_retry", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):         # the window dies before the copy is renamed
                self.move(folder)
        self.assertTrue((self.record / "moved.json").is_file())
        self.assertEqual(sha256_file(self.copy / "export-receipt.json"), self.receipt["receipt_sha256"])
        answer = self.move(folder)                             # the record is written anew, then the copy goes
        self.assertGreater(answer["freed_bytes"], 0)
        self.assertFalse(self.copy.exists())
        self.assertEqual([path.name for path in (self.cache / "moved").iterdir()], [RUN])
        self.verify()

    def test_a_move_cut_short_after_the_copy_was_renamed_aside_is_cleaned(self):
        folder = self.save()
        size = sum(path.stat().st_size for path in self.copy.rglob("*") if path.is_file())
        real = shutil.rmtree

        def dies(path, *arguments, **keywords):
            if Path(path).name.startswith("." + RUN + ".moved-"):
                raise KeyboardInterrupt
            return real(path, *arguments, **keywords)

        with patch.object(wsl_client.shutil, "rmtree", side_effect=dies):
            with self.assertRaises(KeyboardInterrupt):
                self.move(folder)
        self.assertEqual(len(list(self.cache.glob("." + RUN + ".moved-*"))), 1)
        self.assertEqual(self.move(folder)["freed_bytes"], size)     # read whole, then what was left goes
        self.assertEqual(list(self.cache.glob("." + RUN + ".moved-*")), [])
        self.assertEqual(self.move(folder)["freed_bytes"], 0)

    def cut_short_aside(self, folder):
        """A move cut short as the window's copy, renamed aside, was being deleted."""
        real = shutil.rmtree

        def dies(path, *arguments, **keywords):
            if Path(path).name.startswith("." + RUN + ".moved-"):
                raise KeyboardInterrupt
            return real(path, *arguments, **keywords)

        with patch.object(wsl_client.shutil, "rmtree", side_effect=dies):
            with self.assertRaises(KeyboardInterrupt):
                self.move(folder)
        return lambda: list(self.cache.glob("." + RUN + ".moved-*"))

    def test_only_this_jobs_leftovers_are_deleted(self):
        # what another job left, named like this one's leftovers, is kept
        folder = self.save()
        others = {self.cache / ("." + RUN + ".moved-second.moved-" + "a" * 32): RUN + ".moved-second",
                  self.cache / ("." + RUN + ".moved-" + "b" * 32 + ".moved-" + "c" * 32): RUN + ".moved-" + "b" * 32,
                  self.cache / ("." + RUN + ".moved-" + "d" * 32): "tiny-other",  # this job's name, another's receipt
                  # another job's copy whose deletion was cut short after its receipt went: only its name says whose
                  self.cache / ("." + RUN + ".moved-third.moved-" + "e" * 32): None}
        for path, owner in others.items():
            shutil.copytree(self.copy, path)
            if owner is None:
                (path / "export-receipt.json").unlink()
            else:
                write_json(path / "export-receipt.json", {"run_id": owner})
        aside = self.cut_short_aside(folder)
        self.assertEqual(len(aside()), 5)                         # this job's copy aside and the four others
        self.assertGreater(self.move(folder)["freed_bytes"], 0)   # read whole: this job's copy aside goes
        self.assertEqual(sorted(aside()), sorted(others))
        self.assertEqual(self.move(folder)["freed_bytes"], 0)
        for path in others:
            self.assertTrue((path / "results/classification.tsv").is_file(), path.name)
        self.verify()

    def test_a_saved_file_changed_before_the_copy_goes_keeps_the_copy(self):
        # Windows holds the files, Linux does not: the last look comes when the copy already has another name
        folder = self.save()
        real, looks = folder_module.HeldFiles.recheck, []

        def changed_at_the_last_look(held):
            looks.append(1)
            if len(looks) == 2:
                raise SavedCopyError("The saved copy changed while it was checked, in the file raw/classification.tsv")
            real(held)

        with patch.object(folder_module.HeldFiles, "recheck", changed_at_the_last_look):
            with self.assertRaisesRegex(SavedCopyError, "changed while it was checked"):
                self.move(folder)
        self.assertEqual(len(looks), 2)
        self.untouched()
        self.assertGreater(self.move(folder)["freed_bytes"], 0)

    @unittest.skipIf(os.name == "nt", "a folder has no names to write through on Windows")
    def test_a_drive_that_cannot_take_the_names_keeps_the_window_copy(self):
        """The files are on the drive, their names are not: after a power failure the only copy would be gone."""
        folder, real = self.save(), os.fsync

        def fsync(error):
            def refuse(descriptor):
                if stat.S_ISDIR(os.fstat(descriptor).st_mode):
                    raise OSError(error, os.strerror(error))
                return real(descriptor)
            return refuse
        for error in (errno.EIO, errno.ENOSPC):
            with patch.object(folder_module.os, "fsync", side_effect=fsync(error)):
                with self.assertRaises(OSError) as refused:
                    self.move(folder)
            self.assertEqual(refused.exception.errno, error)
            self.untouched()
        with patch.object(folder_module.os, "fsync", side_effect=fsync(errno.EINVAL)):      # it does not know how to
            self.assertGreater(self.move(folder)["freed_bytes"], 0)

    @unittest.skipIf(os.name == "nt", "Windows holds the files: nothing can change them then")
    def test_on_linux_a_change_after_the_check_is_seen(self):
        folder = self.save()
        real = wsl_client.publish_directory

        def publish(staging, record, **how):
            real(staging, record, **how)
            flip(folder / "raw/classification.tsv")

        with patch.object(wsl_client, "publish_directory", side_effect=publish):
            with self.assertRaisesRegex(SavedCopyError, "changed while it was checked, in the file raw/classification.tsv"):
                self.move(folder)
        self.untouched()

    def test_a_stop_as_the_last_file_is_read_keeps_what_a_move_left(self):
        # a Stop that comes as the last file's hash ends is seen before anything goes
        folder = self.save()
        aside = self.cut_short_aside(folder)
        files = sum(1 for name in self.receipt["inventory"] if name.startswith("results/"))
        real, hashed = folder_module._sha_stream, []

        def last(stream, check=None):
            digest = real(stream, check)
            hashed.append(1)
            return digest

        def check():
            if len(hashed) == files:
                raise ProcessCancelled("Stopped")

        with patch.object(folder_module, "_sha_stream", side_effect=last):
            with self.assertRaises(ProcessCancelled):
                self.move(folder, check=check)
        self.assertEqual(len(hashed), files)
        self.assertEqual(len(aside()), 1)                          # kept
        self.assertGreater(self.move(folder)["freed_bytes"], 0)
        self.assertEqual(aside(), [])

    def saved_files(self, folder):
        return [folder.joinpath(*folder_module.saved_name(name.removeprefix("results/")).split("/"))
                for name in sorted(self.receipt["inventory"]) if name.startswith("results/")]

    @unittest.skipUnless(os.name == "nt", "share modes are Windows'")
    def test_no_program_can_change_a_saved_file_while_the_windows_copy_goes(self):
        folder = self.save()
        real, refused = wsl_client._delete_tree, []
        other = folder.parent / "elsewhere"

        def another_program(path):
            # just before the window's copy is deleted, every saved file is held: none can be
            # written, renamed or deleted, nor the folders it lies in renamed
            for file in self.saved_files(folder):
                for attempt in (lambda: file.open("r+b").close(), lambda: file.rename(file.with_name("x")),
                                file.unlink, lambda: os.rename(file.parent, other)):
                    try:
                        attempt()
                    except PermissionError:
                        refused.append(file.name)
                    else:
                        self.fail("Changed while held: " + str(file))
            return real(path)

        with patch.object(wsl_client, "_delete_tree", side_effect=another_program):
            self.assertGreater(self.move(folder)["freed_bytes"], 0)
        self.assertEqual(len(refused), 4 * len(self.saved_files(folder)))
        self.assertFalse(self.copy.exists())
        self.verify()                                                   # still whole, read again
        with open(folder / "raw/classification.tsv", "r+b"):            # free once the move is over
            pass

    def test_a_saved_file_changed_after_it_was_read_deletes_nothing(self):
        # where files cannot be held (another file system, or a program that changed one anyway):
        # the file is found changed just before the record is published
        folder = self.save()
        first = self.saved_files(folder)[0]
        calls = []

        def check():
            calls.append(1)
            if len(calls) == 3:                 # the first file read and held, the second not yet
                with open(first, "ab") as stream:
                    stream.write(b"\n")

        with patch.object(folder_module, "_open_held", side_effect=lambda path: open(path, "rb", buffering=0)):
            with self.assertRaisesRegex(SavedCopyError, "changed while it was checked, in the file "
                                        + str(first.relative_to(folder).as_posix())):
                self.move(folder, check=check)
        self.untouched()

    def test_a_saved_file_open_in_another_program_deletes_nothing(self):
        folder = self.save()
        error = PermissionError(13, "The process cannot access the file")
        with patch.object(folder_module, "_open_held", side_effect=error):
            with self.assertRaisesRegex(SavedCopyError, "is open in another program"):
                self.move(folder)
        self.untouched()

    def test_a_deletion_held_up_reports_only_what_it_freed(self):
        folder = self.save()
        size = sum(path.stat().st_size for path in self.copy.rglob("*") if path.is_file())
        real = shutil.rmtree

        def partly(path, *arguments, **keywords):
            path = Path(path)
            if path.name.startswith("." + RUN + ".moved-"):
                real(path / "results")
                raise PermissionError(13, "A scanner holds a file")
            return real(path, *arguments, **keywords)

        with patch.object(wsl_client.shutil, "rmtree", side_effect=partly):
            answer = self.move(folder)
        [aside] = self.cache.glob("." + RUN + ".moved-*")
        left = sum(path.stat().st_size for path in aside.rglob("*") if path.is_file())
        self.assertGreater(left, 0)
        self.assertEqual(answer["freed_bytes"], size - left)
        self.assertFalse(self.copy.exists())
        self.verify()
        self.assertEqual(self.move(folder)["freed_bytes"], left)      # the next whole read deletes the rest
        self.assertEqual(list(self.cache.glob("." + RUN + ".moved-*")), [])

    @unittest.skipUnless(os.name == "nt", "junctions are Windows'")
    def test_a_folder_under_another_name_of_the_windows_cache_is_refused(self):
        # a second name of the cache's folder (a junction here; a substituted or mapped drive alike)
        import _winapi
        link = self.out / "cache-link"
        _winapi.CreateJunction(str(self.cache.resolve()), str(link))   # plain names, not the long-path form
        self.addCleanup(lambda: os.rmdir(link) if os.path.lexists(link) else None)
        self.assertTrue(wsl_client._inside(link / RUN, self.cache))
        with patch.object(Path, "resolve", lambda path, strict=False: path):
            # names not resolved: found by the folders' identities
            self.assertTrue(wsl_client._inside(link / RUN / "results", self.cache))
            self.assertFalse(wsl_client._inside(self.out / "x", self.cache))
        self.assertFalse(wsl_client._inside(self.out, self.cache))

    def test_a_turn_kept_in_one_folder_is_not_moved_to_another(self):
        self.move(self.save())
        elsewhere = self.out / "elsewhere"
        elsewhere.mkdir()
        with self.assertRaisesRegex(WslClientError, "kept in another folder"):
            self.move(elsewhere)

    def test_a_changed_record_or_a_folder_gone_is_refused(self):
        folder = self.save()
        self.move(folder)
        self.verify(full=False)
        for name in ("manifest.json", "state.json", "export-receipt.json"):
            with self.subTest(name=name):
                path = self.record / name
                original = path.read_bytes()
                path.write_bytes(original.replace(b"completed", b"completeD").replace(b"tiny-job", b"tiny-joB"))
                with self.assertRaisesRegex(WslClientError, "was changed"):
                    self.verify()
                path.write_bytes(original)
        with self.assertRaisesRegex(WslClientError, "another job or runtime"):
            self.verify(runtime_fingerprint="9" * 64)
        with self.assertRaisesRegex(WslClientError, "another job or runtime"):
            verify_moved_copy(self.record, run_id="tiny-other", **PINS)
        shutil.rmtree(folder)
        with self.assertRaisesRegex(SavedCopyError, "saved folder is missing"):
            self.verify(full=False)


class MoveResultsTests(unittest.TestCase):
    """The window's controller: the turn opens from its folder, by size in the job list and read
    whole when opened; a folder gone or changed is named and never exported again."""

    def setUp(self):
        self.workspace = WorkspaceTestDirectory()
        self.addCleanup(self.workspace.cleanup)
        self.root = Path(self.workspace.name)
        self.config = {"schema_version": 1, "distribution": "Move fixture", "user": "root",
                       "linux_root": "/root/metapool-wsl-runtime-v1", "python": "/usr/bin/python3",
                       "worker_module": "metapool.runtime.wsl_worker", "runtime_id": "tiny-runtime",
                       "runtime_fingerprint": "1" * 64, "worker_manifest_sha256": "2" * 64}
        write_json(self.root / "wsl-worker.json", self.config)
        source = self.root / "native"
        self.native = {RUN: (source, greedy_bundle(source))}
        self.native_state = {}      # what the worker adds to the job's state: released, once it is
        self.calls, self.mappings, self.clients = [], {}, []
        self.addCleanup(lambda: [client.close() for client in self.clients])
        self.out = self.root / "out"
        self.out.mkdir()
        outer = self

        class Transport:
            error = None
            stderr_tail = b""

            def __init__(self, argv, **kwargs):
                self.argv = argv

            def close(self, **kwargs):
                return {"worker_exit_confirmed": True}

            def request(self, operation, arguments=None, **kwargs):
                arguments = arguments or {}
                outer.calls.append(operation)
                if operation == "hello":
                    return {"protocol_version": 1, "runtime_id": "tiny-runtime", "fingerprint": "1" * 64,
                            "worker_manifest_sha256": "2" * 64, "upstream_commit": COMMIT,
                            "distribution": outer.config["distribution"], "linux_root": outer.config["linux_root"],
                            "user": 0}
                if operation == "catalog":
                    return {"engines": {}, "databases": {}}
                if operation == "list_runs":
                    return {"runs": [dict(copy.deepcopy(receipt["state"]), **outer.native_state)
                                     for _, receipt in outer.native.values()], "next_cursor": None}
                if operation in {"execute", "status"}:
                    value = {"run_id": arguments["run_id"],
                             "state": dict(copy.deepcopy(outer.native[arguments["run_id"]][1]["state"]),
                                           **outer.native_state)}
                    return SimpleNamespace(wait=lambda: value) if kwargs.get("wait") is False else value
                if operation == "export_results":
                    source, receipt = outer.native[arguments["run_id"]]
                    shutil.copytree(source, outer.mappings[arguments["destination"]], dirs_exist_ok=True)
                    return copy.deepcopy(receipt)
                raise AssertionError("Unexpected native operation: " + operation)

        self.transport = Transport

    def controller(self):
        def mapper(path):
            mapped = "/mnt/c/move-fixture/" + str(len(self.mappings))
            self.mappings[mapped] = Path(path)
            return mapped
        client = WslJobController(self.root, transport_factory=self.transport, path_mapper=mapper)
        self.clients.append(client)
        with patch.object(wsl_client.shutil, "which", return_value="wsl.exe"):
            client.connect()
        return client

    def exports(self):
        return self.calls.count("export_results")

    def finished(self):
        """A finished turn: executed (its copy published and verified), saved whole, released."""
        client = self.controller()
        result = client.execute(RUN)
        folder = save_results_folder(client.result_view(result)["results_root"], self.out, RUN, complete=True)
        self.native_state = {"released": True}
        return client, result, folder

    def moved(self):
        client, _, folder = self.finished()
        return client, folder, client.move_results(RUN, folder)

    def kept_in(self, client):
        return json.loads((client.cache_root / "moved" / RUN / "moved.json").read_text(encoding="utf-8"))["folder"]

    def test_a_turn_kept_in_its_folder_opens_from_it_and_is_never_exported_again(self):
        client, folder, answer = self.moved()
        self.assertFalse((client.cache_root / RUN).exists())
        self.assertTrue(same(answer["classification"], folder / "raw/classification.tsv"))
        view = client.result_view(Path(answer["classification"]))
        self.assertTrue(same(view["results_root"], folder))
        self.assertTrue(same(view["report_path"], folder / "report"))
        self.assertTrue(same(view["krona_html"], folder / "kaiju/krona.html"))
        self.assertTrue(same(view["saved_folder"], folder))
        self.assertEqual(view["saved_folder"], self.kept_in(client))
        record = client.load(RUN)
        self.assertEqual((record["state"], record["result_path"]), ("completed", answer["classification"]))
        self.assertEqual(record["saved_folder"], self.kept_in(client))
        exports = self.exports()
        fresh = self.controller()
        records = {row["run_id"]: row for row in fresh.refresh_runs()}
        self.assertEqual(records[RUN]["state"], "completed")
        self.assertEqual(records[RUN]["saved_folder"], self.kept_in(client))
        self.assertTrue(same(fresh.execute(RUN), folder / "raw/classification.tsv"))
        self.assertEqual(self.exports(), exports)

    def test_a_folder_changed_or_gone_is_named_and_nothing_is_exported(self):
        client, folder, _ = self.moved()
        flip(folder / "raw/classification.tsv")
        fresh = self.controller()
        records = {row["run_id"]: row for row in fresh.refresh_runs()}
        self.assertEqual(records[RUN]["state"], "completed")        # the job list looks at sizes only
        exports = self.exports()
        with self.assertRaisesRegex(WslClientError, "kept only in the folder") as raised:
            fresh.execute(RUN)                                        # opened: read whole
        self.assertIn("raw/classification.tsv", str(raised.exception))
        flip(folder / "raw/classification.tsv")                      # put back, then the folder renamed
        aside = folder.with_name(folder.name + "-x")
        folder.rename(aside)
        records = {row["run_id"]: row for row in fresh.refresh_runs()}
        self.assertEqual(records[RUN]["state"], "failed")
        self.assertFalse(records[RUN]["can_resume"])
        kept = self.kept_in(fresh)
        self.assertEqual(records[RUN]["error"], MOVED_COPY_MESSAGE.format(
            folder=kept, reason="The saved folder is missing: " + kept))
        with self.assertRaisesRegex(WslClientError, "kept only in the folder"):
            fresh.execute(RUN)
        self.assertEqual(self.exports(), exports)
        aside.rename(folder)                                          # its name back: the turn is whole again
        records = {row["run_id"]: row for row in fresh.refresh_runs()}
        self.assertEqual(records[RUN]["state"], "completed")
        self.assertNotIn("error", {key for key, value in records[RUN].items() if value})
        self.assertTrue(same(fresh.execute(RUN), folder / "raw/classification.tsv"))
        self.assertEqual(self.exports(), exports)

    def test_what_a_move_cut_short_left_goes_only_after_a_whole_read(self):
        client, result, folder = self.finished()
        real = shutil.rmtree

        def dies(path, *arguments, **keywords):
            if Path(path).name.startswith("." + RUN + ".moved-"):
                raise KeyboardInterrupt                        # the window dies as the copy goes
            return real(path, *arguments, **keywords)

        with patch.object(wsl_client.shutil, "rmtree", side_effect=dies):
            with self.assertRaises(KeyboardInterrupt):
                client.move_results(RUN, folder)
        aside = lambda: list(client.cache_root.glob("." + RUN + ".moved-*"))
        self.assertEqual(len(aside()), 1)
        flip(folder / "raw/classification.tsv")              # the size kept
        fresh = self.controller()
        records = {row["run_id"]: row for row in fresh.refresh_runs()}
        self.assertEqual(records[RUN]["state"], "completed")  # the job list looks at sizes only...
        self.assertEqual(len(aside()), 1)                     # ...and deletes nothing on that look
        with self.assertRaisesRegex(WslClientError, "kept only in the folder"):
            fresh.execute(RUN)                                # read whole: the folder differs
        self.assertEqual(len(aside()), 1)                     # the whole copy aside is kept
        flip(folder / "raw/classification.tsv")              # put back
        self.assertTrue(same(fresh.execute(RUN), folder / "raw/classification.tsv"))
        self.assertEqual(aside(), [])                         # read whole and held: deleted now

    def test_stop_while_a_turn_kept_in_its_folder_is_read_whole(self):
        _, folder, _ = self.moved()
        fresh = self.controller()
        fresh.refresh_runs()
        real = folder_module._sha

        def stops(path, check=None):
            fresh._cancel_requested.set()                   # Stop, while the first file is read
            return real(path, check)

        with patch.object(folder_module, "_sha", side_effect=stops):
            with self.assertRaises(ProcessCancelled):
                fresh.execute(RUN)
        self.assertTrue((fresh.cache_root / "moved" / RUN / "moved.json").is_file())
        self.assertTrue(same(fresh.execute(RUN), folder / "raw/classification.tsv"))
        self.assertEqual(fresh.load(RUN)["state"], "completed")

    def test_a_stop_as_the_last_file_is_read_keeps_what_a_move_left(self):
        # when a turn kept in its folder is opened, a Stop that comes as the
        # last file's hash ends is seen before what a move left is deleted
        client, result, folder = self.finished()
        real_rmtree = shutil.rmtree

        def dies(path, *arguments, **keywords):
            if Path(path).name.startswith("." + RUN + ".moved-"):
                raise KeyboardInterrupt
            return real_rmtree(path, *arguments, **keywords)

        with patch.object(wsl_client.shutil, "rmtree", side_effect=dies):
            with self.assertRaises(KeyboardInterrupt):
                client.move_results(RUN, folder)
        aside = lambda: list(client.cache_root.glob("." + RUN + ".moved-*"))
        fresh = self.controller()
        fresh.refresh_runs()
        files = sum(1 for name in self.native[RUN][1]["inventory"] if name.startswith("results/"))
        real, hashed = folder_module._sha_stream, []

        def last(stream, check=None):
            digest = real(stream, check)
            hashed.append(1)
            if len(hashed) == files:
                fresh._cancel_requested.set()
            return digest

        with patch.object(folder_module, "_sha_stream", side_effect=last):
            with self.assertRaises(ProcessCancelled):
                fresh.execute(RUN)
        self.assertEqual(len(aside()), 1)                          # kept
        self.assertTrue(same(fresh.execute(RUN), folder / "raw/classification.tsv"))
        self.assertEqual(aside(), [])

    def test_moving_needs_the_windows_verified_copy(self):
        client = self.controller()
        with self.assertRaisesRegex(WslClientError, "no verified copy of this analysis; nothing was deleted"):
            client.move_results(RUN, self.out)

    def test_a_move_cut_short_leaves_the_windows_copy_in_use(self):
        client, result, folder = self.finished()
        with patch.object(wsl_client, "with_lock_retry", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                client.move_results(RUN, folder)
        fresh = self.controller()
        fresh.refresh_runs()
        record = fresh.load(RUN)
        self.assertTrue(same(record["result_path"], result))          # the window's copy, still whole
        self.assertNotIn("saved_folder", record)
        answer = fresh.move_results(RUN, folder)
        self.assertGreater(answer["freed_bytes"], 0)
        self.assertEqual(fresh.load(RUN)["saved_folder"], self.kept_in(fresh))
        self.assertTrue(same(self.kept_in(fresh), folder))


if __name__ == "__main__":
    unittest.main()
