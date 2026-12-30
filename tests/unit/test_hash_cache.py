"""Hash cache of unchanged pinned files (registry.cached_sha256)."""
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from metapool.engines.kaiju import registry  # noqa: E402


class HashCacheTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "pinned.bin"
        self.path.write_bytes(b"protein residues")
        self.reads = 0

    def compute(self, path):
        self.reads += 1
        return registry._read_sha256(path)

    def test_recently_changed_file_is_read_every_time(self):
        # A same-size rewrite within one clock tick keeps the file identity.
        first = registry.cached_sha256(self.path, self.compute)
        self.path.write_bytes(b"protein residuez")
        second = registry.cached_sha256(self.path, self.compute)
        self.assertEqual(self.reads, 2)
        self.assertNotEqual(first, second)
        self.assertEqual(second, registry.sha256_file(self.path))

    def test_database_hashing_drops_the_read_pages_from_the_cache(self):
        # hundreds of GB of database must not stay in the Linux page cache;
        # other files (read again right after their hash) keep their pages.
        mib = 1024 * 1024
        self.path.write_bytes(bytes(range(256)) * (5 * mib // 256) + b"tail")
        dropped = []
        with patch.object(registry, "DROP_CACHE_BYTES", 2 * mib), \
                patch.object(registry.os, "POSIX_FADV_DONTNEED", 4, create=True), \
                patch.object(registry.os, "posix_fadvise",
                             lambda fd, offset, length, advice: dropped.append((offset, length, advice)), create=True):
            digest = registry._read_sha256(self.path)
            self.assertEqual(dropped, [])
            self.assertEqual(registry._read_sha256(self.path, drop_cache=True), digest)
        self.assertEqual(digest, hashlib.sha256(self.path.read_bytes()).hexdigest())
        self.assertEqual(dropped, [(0, 2 * mib, 4), (2 * mib, 2 * mib, 4), (4 * mib, mib + 4, 4)])
        checks = []
        self.assertEqual(registry._read_sha256(self.path, lambda: checks.append(1), drop_cache=True), digest)
        self.assertEqual(len(checks), 6)
        # a file system refusing the advice never fails the hash; it is not asked again
        refused = []
        def refuse(*arguments):
            refused.append(arguments)
            raise OSError(22, "Invalid argument")
        with patch.object(registry, "DROP_CACHE_BYTES", 2 * mib), \
                patch.object(registry.os, "POSIX_FADV_DONTNEED", 4, create=True), \
                patch.object(registry.os, "posix_fadvise", refuse, create=True):
            self.assertEqual(registry._read_sha256(self.path, drop_cache=True), digest)
        self.assertEqual(len(refused), 1)

    def test_store_keeps_the_packed_part_arrays(self):
        # nr_euk: ~6.8 million records per part, 8 bytes per record in .off/.ord/.tax/.noff
        self.assertLess(registry.STORE_MIN_BYTES, 8 * 6_000_000)

    def test_settled_file_is_read_once_until_it_changes(self):
        later = time.time_ns() + 10 * registry.STABLE_NS
        with patch.object(registry.time, "time_ns", return_value=later):
            first = registry.cached_sha256(self.path, self.compute)
            self.assertEqual(registry.cached_sha256(self.path, self.compute), first)
            self.assertEqual(self.reads, 1)
            self.path.write_bytes(b"other protein residues")
            self.assertNotEqual(registry.cached_sha256(self.path, self.compute), first)
            self.assertEqual(self.reads, 2)


class KnownDigestTests(unittest.TestCase):
    """A file read before is only looked at, by os.stat, and helper processes are told what was read."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.paths = [self.root / f"{number}.bin" for number in range(4)]
        for number, path in enumerate(self.paths):
            path.write_bytes(b"residues of part %d" % number)
        self.digests = [hashlib.sha256(path.read_bytes()).hexdigest() for path in self.paths]
        registry._HASHED.clear()
        self.addCleanup(registry._HASHED.clear)
        self.read, original = [], registry._read_sha256

        def reading(path, *checks, **options):
            self.read.append(Path(path).name)
            return original(path, *checks, **options)
        self.enterContext(patch.object(registry, "_read_sha256", reading))
        self.enterContext(patch.object(registry.time, "time_ns", return_value=time.time_ns() + 10 * registry.STABLE_NS))

    def test_only_what_was_not_read_before_is_read(self):
        self.assertEqual([registry.known_sha256(path) for path in self.paths], [None] * 4)
        self.assertEqual(self.read, [])  # looking reads nothing
        registry.sha256_file(self.paths[2])
        self.assertEqual(registry.known_sha256(self.paths[2]), self.digests[2])
        self.assertEqual(registry.hash_files(self.paths), self.digests)
        self.assertEqual(sorted(self.read), ["0.bin", "1.bin", "2.bin", "3.bin"])
        with patch.object(registry, "ThreadPoolExecutor", side_effect=AssertionError("no threads for a look")):
            self.assertEqual(registry.hash_files(self.paths), self.digests)
        self.assertEqual(len(self.read), 4)
        self.assertEqual(registry.hash_files([]), [])

    def test_a_file_changed_cut_or_replaced_is_read_again(self):
        registry.hash_files(self.paths)
        self.paths[0].write_bytes(b"RESIDUES of part 0")                          # the same size
        self.paths[1].write_bytes(b"residues")                                    # cut
        times = self.paths[2].stat()
        other = self.root / "other"
        other.write_bytes(b"residues of part X")                                  # another file with the same name,
        os.utime(other, ns=(times.st_atime_ns, times.st_mtime_ns))                # the same size and the same time
        os.replace(other, self.paths[2])
        self.read.clear()
        found = registry.hash_files(self.paths)
        self.assertEqual(sorted(self.read), ["0.bin", "1.bin", "2.bin"])
        self.assertEqual(found, [hashlib.sha256(path.read_bytes()).hexdigest() for path in self.paths])
        self.assertEqual([one == two for one, two in zip(found, self.digests)], [False, False, False, True])

    @unittest.skipUnless(sys.platform == "linux", "Windows keeps no time of the last change of a file's facts")
    def test_a_file_changed_with_its_time_set_back_is_read_again(self):
        registry.hash_files(self.paths)
        times = self.paths[0].stat()
        self.paths[0].write_bytes(b"RESIDUES of part 0")
        os.utime(self.paths[0], ns=(times.st_atime_ns, times.st_mtime_ns))
        self.assertIsNone(registry.known_sha256(self.paths[0]))

    def test_a_missing_file_is_an_error_not_an_unknown_one(self):
        registry.hash_files(self.paths)
        self.paths[3].unlink()
        for look in (registry.known_sha256, registry.sha256_file, lambda path: registry.hash_files([path]),
                     lambda path: registry.known_digests([path])):
            with self.assertRaises(FileNotFoundError):
                look(self.paths[3])

    def test_another_process_is_told_what_was_read(self):
        registry.hash_files(self.paths[:2])
        pairs, unread = registry.known_digests(self.paths)
        self.assertEqual(([digest for _, digest in pairs], unread),
                         (self.digests[:2], sum(path.stat().st_size for path in self.paths[2:])))
        registry._HASHED.clear()  # another process
        self.read.clear()
        registry.know(pairs)
        self.paths[1].write_bytes(b"changed since")
        self.assertEqual(registry.sha256_file(self.paths[0]), self.digests[0])
        self.assertNotEqual(registry.sha256_file(self.paths[1]), self.digests[1])
        self.assertEqual(self.read, ["1.bin"])


class HashStoreTests(unittest.TestCase):
    """Digests of large files survive the process (a new window session)."""
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "part0001.fmi"
        self.path.write_bytes(b"index")
        self.store = self.root / "state" / "file-hashes.txt"
        self.reads = 0
        self.addCleanup(self.forget)
        self.limit = patch.object(registry, "STORE_MIN_BYTES", 1)
        self.limit.start()
        self.addCleanup(self.limit.stop)
        self.later = patch.object(registry.time, "time_ns", return_value=time.time_ns() + 10 * registry.STABLE_NS)
        self.later.start()
        self.addCleanup(self.later.stop)

    @staticmethod
    def forget():
        registry._store = None
        registry._SAVED.clear()
        registry._HASHED.clear()

    def compute(self, path):
        self.reads += 1
        return registry._read_sha256(path)

    def new_session(self):
        registry._HASHED.clear()
        registry.use_hash_store(self.store)

    def test_a_new_session_does_not_read_the_file_again(self):
        self.new_session()
        first = registry.cached_sha256(self.path, self.compute)
        self.new_session()
        self.assertEqual(registry.cached_sha256(self.path, self.compute), first)
        self.assertEqual(self.reads, 1)

    def test_a_changed_file_is_read_again(self):
        self.new_session()
        first = registry.cached_sha256(self.path, self.compute)
        self.path.write_bytes(b"INDEX and more")
        self.new_session()
        self.assertNotEqual(registry.cached_sha256(self.path, self.compute), first)
        self.assertEqual(self.reads, 2)

    def test_small_files_stay_out_and_a_torn_line_is_ignored(self):
        self.new_session()
        with patch.object(registry, "STORE_MIN_BYTES", 1024):
            registry.cached_sha256(self.path, self.compute)
        self.assertFalse(self.store.exists())
        self.store.write_text("12 34 torn\n", encoding="ascii")
        self.new_session()
        self.assertEqual(registry._SAVED, {})

    def line(self, path, digest):
        return " ".join(map(str, registry._identity_key(path)[2:])) + " " + digest + "\n"

    def test_digests_another_process_appends_are_used_without_reading(self):
        # a database builder appends while the window's worker runs.
        self.new_session()
        with self.store.open("a", encoding="ascii") as stream:
            stream.write(self.line(self.path, "ab" * 32))
        self.assertEqual(registry.cached_sha256(self.path, self.compute), "ab" * 32)
        self.assertEqual(self.reads, 0)

    def test_a_line_still_being_written_waits_and_a_cut_store_is_read_again(self):
        self.store.parent.mkdir(parents=True)
        line = self.line(self.path, "cd" * 32)
        self.store.write_text(self.line(self.root / "state", "00" * 32) + line[:30], encoding="ascii")
        self.new_session()
        self.assertEqual(len(registry._SAVED), 1)
        with self.store.open("a", encoding="ascii") as stream:
            stream.write(line[30:])
        self.assertEqual(registry.cached_sha256(self.path, self.compute), "cd" * 32)
        # replaced by a shorter store: what it lists now, nothing else
        other = self.root / "part0002.fmi"
        other.write_bytes(b"other index")
        self.store.write_text(self.line(other, "ef" * 32), encoding="ascii")
        self.assertEqual(registry.cached_sha256(other, self.compute), "ef" * 32)
        self.assertEqual(registry._SAVED, {registry._identity_key(other)[2:]: "ef" * 32})
        self.assertEqual(self.reads, 0)

    def test_parallel_files_keeps_the_order(self):
        paths = [self.root / f"{n}.bin" for n in range(12)]
        for n, path in enumerate(paths):
            path.write_bytes(str(n).encode())
        self.assertEqual(registry.parallel_files(lambda path: path.read_bytes(), paths),
                         [str(n).encode() for n in range(12)])



class StopDuringHashTests(unittest.TestCase):
    def test_a_long_hash_stops_on_request(self):
        # the first check of a large database takes hours: it can be stopped
        from metapool.engines.kaiju.registry import sha256_file
        from metapool.platform.process import ProcessCancelled
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "part.fmi"
            path.write_bytes(b"x" * (3 * 1024 * 1024))
            blocks = []
            def stop():
                blocks.append(1)
                if len(blocks) == 2:
                    raise ProcessCancelled("Request was cancelled")
            with self.assertRaises(ProcessCancelled):
                sha256_file(path, check=stop)
            self.assertEqual(len(blocks), 2)

if __name__ == "__main__":
    unittest.main()
