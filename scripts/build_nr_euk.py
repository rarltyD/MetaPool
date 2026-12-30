"""Build a fresh nr_euk (NCBI nr as of today) as a MetaPool database, on one disk.

Runs inside the MetaPool WSL system (or Ubuntu) with the runtime's Python:

  R=$(ls -d ~/metapool-wsl-runtime-v* | sort -V | tail -1)
  $R/runtime/python/launch-python -B scripts/build_nr_euk.py --threads 15

Same proteins as `kaiju-makedb -s nr_euk` (unchanged kaiju-convertNR of Kaiju
1.10.3 with kaiju-taxonlistEuk.tsv and kaiju-excluded-accessions.txt, -a), but
NCBI no longer publishes nr.gz, so nr is read from its BLAST volumes. Steps
(each restartable with the same command; finished work is kept):

  1. Downloads: the volume list (nr-prot-metadata.json), taxdump, the accession
     table (prot.accession2taxid.FULL by default). Every file is MD5-checked;
     downloads continue from the same byte after any break and wait out
     network troubles. The MD5 of every volume is read before the first volume
     (one nr release): a file NCBI replaced later is refused and the run stops.
  2. Volumes, in batches: each nr.NNN.tar.gz is downloaded (up to --batch +
     --prefetch archives wait on the disk, ~3 GB each, nr.000 49 GB), only its
     .pin/.phr/.psq are unpacked, dumped by blastdb_volume.py (= blastdbcmd
     -outfmt %f -ctrl_a), filtered by kaiju-convertNR with the batch's rows of
     the accession table (mpmem accfilter), appended in volume order to
     <work>/kaiju_db_nr_euk.faa, then removed. Proteins without any of the 20
     amino acids are left out (they never match; Kaiju's database length does
     not count them: bwt->len - nseq).
  3. Parts: the fewest whose index fits the analysis PC (--target-ram-gb,
     default this PC) and this PC's memory for building (database/sizing.py).
     The first run's choices (database ID, parts, table) are kept in
     <work>/state.json: a later run without options continues the same build.
  4. The disk-saving build (database/lean_build.py): packed proteins only, the
     FASTA removed after the split, then one index at a time. Every part passes
     the Kaiju last-letter probe before publication. A failed or interrupted
     build continues with the same command.
  5. Every file pinned as a job pins it (hash store). Report:
     <work>/build_nr_euk.<db-id>.json.

Disk (one file system for --work and the runtime's databases): at the peak
(the last index) ~2.4 bytes per letter of nr_euk with the residues three per 13
bits (the only format of new builds; plain: ~2.8). nr of
2026-11-04 gave nr_euk 389 G letters: peak ~0.91 TB, the published database
~0.83 TB (plain ~1.09 / ~1.01 TB). The script estimates it before starting and
stops if the disk is too small.
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import email.utils
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import time
import traceback
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
from metapool import kaiju_pins  # noqa: E402
from metapool.database.catalog import DatabaseCatalog  # noqa: E402
from metapool.database.lean_build import build_database_lean, disk_need_bytes, lean_staging  # noqa: E402
from metapool.database.manager import PARTITION_V1, database_id  # noqa: E402
from metapool.results.packed_reference import PACKED, PLAIN  # noqa: E402
from metapool.database.sizing import GIB, INDEX_PER_LETTER, plan_parts  # noqa: E402
from metapool.engines.kaiju.registry import (EngineError, EngineRegistry, default_hash_store,  # noqa: E402
                                             sha256_file, use_hash_store)
from metapool.database import native_pack  # noqa: E402
from metapool.results.packed_reference import database_packed_reference, restore_prepared_fasta  # noqa: E402
from metapool.platform.disk import in_wsl, linux_disk_file  # noqa: E402
from metapool.platform.process import stoppable  # noqa: E402
from metapool.runtime.helpers import python_command  # noqa: E402
from metapool.runtime.selection import complete_runtimes  # noqa: E402
from nr_euk_from_fmi import PackageRefused, part_sequences, probe  # noqa: E402

NCBI = "https://ftp.ncbi.nlm.nih.gov"
METADATA = "blast/db/nr-prot-metadata.json"
TABLES = {"full": "pub/taxonomy/accession2taxid/prot.accession2taxid.FULL.gz",
          "standard": "pub/taxonomy/accession2taxid/prot.accession2taxid.gz"}
# NCBI's own copy of its BLAST databases in Google Cloud: dated folders that are never
# changed, the volume files as they are (no archives), an MD5 for every file.
CLOUD = "https://storage.googleapis.com/blast-db"
CLOUD_API = "https://storage.googleapis.com/storage/v1/b/blast-db/o"
PARTS = ("pin", "phr", "psq")
UTIL = ROOT / kaiju_pins.SOURCE / "util"
UPSTREAM = kaiju_pins.UPSTREAM_BUILD
TOOLS = Path.home() / ".local/share/metapool/tools"
# nr_euk / nr in letters: 2023 nr_euk had 130 G letters; the share is not
# published, so the disk check before the download assumes the upper end.
EUK_SHARE_HIGH = 0.62
# The network may be away for a night or a weekend: a request is repeated (pause
# up to 5 minutes) until it had no success for this long.
PATIENCE_SECONDS = 72 * 3600
PROGRESS_SECONDS = 300  # a download line in the log every 5 minutes
MD5_ROUNDS = 3  # whole downloads of one file that may fail its MD5
RETRY_HTTP = {408, 425, 429, 500, 502, 503, 504}


class ReleaseChanged(RuntimeError):
    """NCBI replaced nr while it was being read: one database is one nr release."""


def log(message):
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + message, flush=True)


def transient(error) -> bool:
    """A network or server trouble worth repeating (not e.g. 404)."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code in RETRY_HTTP
    return isinstance(error, (OSError, http.client.HTTPException))


def durable(path: Path) -> None:
    """Flush a written file to the disk (a power cut must not leave a marker or a
    state pointing at data that never reached the disk)."""
    with open(path, "rb+") as stream:
        os.fsync(stream.fileno())


def durable_dir(folder: Path) -> None:
    descriptor = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def mark(path: Path, text: str = "") -> None:
    """Write a small marker/state file atomically and durably."""
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "w") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    durable_dir(path.parent)


def open_source(relative, local_dir):
    if local_dir and (Path(local_dir) / Path(relative).name).exists():
        return open(Path(local_dir) / Path(relative).name, "rb")
    return urllib.request.urlopen(f"{NCBI}/{relative}", timeout=300)


def with_retries(label, action):
    """A small network read, repeated while the trouble is transient."""
    started, attempt = time.monotonic(), 0
    while True:
        try:
            return action()
        except Exception as error:
            attempt += 1
            if not transient(error) or time.monotonic() - started > PATIENCE_SECONDS:
                raise RuntimeError(f"{label}: {error}") from error
            pause = min(300, 10 * attempt)
            log(f"{label}: {error}; again in {pause} s")
            time.sleep(pause)


def remote_md5(relative, local_dir):
    """(MD5, Last-Modified as a UNIX time or None) of NCBI's .md5 file."""
    def read():
        with open_source(relative + ".md5", local_dir) as stream:
            stamp = getattr(stream, "headers", {}).get("Last-Modified") if hasattr(stream, "headers") else None
            modified = email.utils.parsedate_to_datetime(stamp).timestamp() if stamp else None
            return stream.read().decode().split()[0], modified
    return with_retries(relative + ".md5", read)


def expected_md5(relative, local_dir):
    return remote_md5(relative, local_dir)[0]


def current_metadata(local_dir):
    """(metadata, Last-Modified as a UNIX time or None) of the volume list at NCBI."""
    def read():
        with open_source(METADATA, local_dir) as stream:
            stamp = getattr(stream, "headers", {}).get("Last-Modified") if hasattr(stream, "headers") else None
            modified = email.utils.parsedate_to_datetime(stamp).timestamp() if stamp else None
            return json.loads(stream.read()), modified
    return with_retries(METADATA, read)


def md5_file(path: Path) -> str:
    digest = hashlib.md5()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(8 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def download(relative, target, local_dir, md5=None, on_mismatch=None, base=NCBI):
    """Download to target.part and continue it after any break (HTTP Range), then
    check the MD5 and rename. A break costs only the bytes in flight. Transient
    troubles (no network, 5xx) are waited out for PATIENCE_SECONDS without
    progress. on_mismatch() runs after a failed MD5 (it raises when NCBI replaced
    the file); MD5_ROUNDS whole downloads may fail before the step gives up."""
    if target.exists():
        # The file that was checked is the file that is used: a copy left by an earlier run is looked at again
        # (it may have been damaged, or replaced by another release's volume of the same name since).
        if md5 is not None and md5_file(target) != md5:
            raise RuntimeError(f"{target} is not the file its MD5 names: remove it and run again")
        return
    partial = target.with_name(target.name + ".part")
    local = Path(local_dir) / Path(relative).name if local_dir else None
    if local is not None and local.exists():
        shutil.copyfile(local, partial)
    stalls, last_progress, rounds = 0, time.monotonic(), 0

    def stalled(reason, now):
        nonlocal stalls
        stalls += 1
        if time.monotonic() - last_progress > PATIENCE_SECONDS:
            raise RuntimeError(f"Could not download {relative}: {reason}")
        pause = min(300, 10 * stalls + 5)
        log(f"{Path(relative).name}: {reason}; {now / 1e9:.2f} GB kept, again in {pause} s")
        time.sleep(pause)
    while True:
        have = partial.stat().st_size if partial.exists() else 0
        total = None
        if local is None or not local.exists():
            try:
                request = urllib.request.Request(f"{base}/{relative}",
                                                 headers={"Range": f"bytes={have}-"} if have else {})
                with urllib.request.urlopen(request, timeout=120) as response:
                    if have and response.status != 206:  # the server ignored the range: start again
                        have = 0
                    if response.status == 206:
                        total = int(response.headers["Content-Range"].rsplit("/", 1)[1])
                    elif response.headers.get("Content-Length"):
                        total = int(response.headers["Content-Length"])
                    with open(partial, "r+b" if have else "wb") as out:
                        out.seek(have)
                        out.truncate()
                        began, said, got = time.monotonic(), time.monotonic(), 0
                        try:
                            for block in iter(lambda: response.read(1 << 20), b""):
                                out.write(block)
                                got += len(block)
                                if time.monotonic() - said >= PROGRESS_SECONDS:
                                    said = time.monotonic()
                                    speed = got / max(1e-9, said - began)
                                    left = f", ~{(total - have - got) / speed / 3600:.1f} h left" if total else ""
                                    log(f"    {Path(relative).name}: {(have + got) / 1e9:.2f}"
                                        + (f" of {total / 1e9:.2f}" if total else "")
                                        + f" GB, {speed / 1e6:.2f} MB/s{left}")
                        finally:
                            out.flush()
                            os.fsync(out.fileno())  # what arrived is kept, whatever ended the stream
            except Exception as error:
                if isinstance(error, urllib.error.HTTPError) and error.code == 416 and have:
                    total = have  # asked past the end: the file is complete
                elif not transient(error):
                    raise
                else:
                    now = partial.stat().st_size if partial.exists() else 0
                    if now > have:
                        stalls, last_progress = 0, time.monotonic()
                    stalled(str(error) or type(error).__name__, now)
                    continue
        size = partial.stat().st_size
        if total is not None and size < total:  # the connection ended early: continue from here
            if size > have:
                stalls, last_progress = 0, time.monotonic()
            else:
                stalled("the connection ended without data", size)
            continue
        if md5 is None or md5_file(partial) == md5:
            partial.replace(target)
            durable_dir(target.parent)
            return
        partial.unlink()
        rounds += 1
        if local is not None and local.exists():
            raise RuntimeError(f"{local} does not match the expected MD5")
        if on_mismatch is not None:
            on_mismatch()
        if rounds >= MD5_ROUNDS:
            raise RuntimeError(f"{relative} failed its MD5 {rounds} times")
        log(f"MD5 mismatch for {relative}: downloading again from the start")


def fetch(relative, target, local_dir, verify=True):
    """Download (or copy) one file with MD5 verification (NCBI .md5 next to it)."""
    if not target.exists():
        download(relative, target, local_dir, expected_md5(relative, local_dir) if verify else None)


def pin_volumes(volumes, release, local_dir):
    """The MD5 of every volume of ONE nr release, read before any volume.

    NCBI replaces the volumes one by one over about an hour and the volume list
    last. A volume file newer than the list means a replacement is going on: the
    MD5s read now could mix two releases, so the build must start later."""
    before, listed = current_metadata(local_dir)
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        rows = list(pool.map(lambda name: remote_md5(f"blast/db/{name}.tar.gz", local_dir), volumes))
    after, listed_after = current_metadata(local_dir)
    newest = max((modified for _, modified in rows if modified is not None), default=None)
    if (before.get("last-updated") != release or after.get("last-updated") != release or listed != listed_after
            or (newest is not None and listed is not None and newest > listed + 60)):
        raise ReleaseChanged("NCBI is publishing a new nr right now")
    return {name: md5 for name, (md5, _) in zip(volumes, rows)}


def cloud_json(url: str):
    def read():
        with urllib.request.urlopen(url, timeout=120) as stream:
            return json.loads(stream.read())
    return with_retries(url.split("?")[0], read)


def cloud_snapshot(metadata: dict) -> dict | None:
    """The dated folder of NCBI's Google Cloud bucket that holds THIS nr release
    (the same last-updated, proteins, letters and volumes as the volume list the
    build started with), and the size and MD5 of every volume file in it.
    None when no folder holds this release or a file has no MD5."""
    facts = ("last-updated", "number-of-sequences", "number-of-letters")
    volumes = [Path(url).name.removesuffix(".tar.gz") for url in metadata["files"]]
    for prefix in sorted(cloud_json(CLOUD_API + "?delimiter=/&fields=prefixes").get("prefixes", []), reverse=True):
        try:
            theirs = cloud_json(f"{CLOUD}/{prefix}nr-prot-metadata.json")
        except RuntimeError:
            continue  # a folder without nr
        names = [Path(url).name.split(".p")[0] for url in theirs.get("files", []) if url.endswith(".psq")]
        if any(theirs.get(key) != metadata.get(key) for key in facts) or sorted(set(names)) != sorted(volumes):
            continue
        files, token = {}, ""
        while True:
            page = cloud_json(f"{CLOUD_API}?prefix={prefix}nr.&fields=nextPageToken,items(name,size,md5Hash)"
                              f"&maxResults=1000{'&pageToken=' + token if token else ''}")
            for item in page.get("items", []):
                name, _, suffix = Path(item["name"]).name.rpartition(".")
                if suffix in PARTS and "md5Hash" in item:
                    files.setdefault(name, {})[suffix] = {"size": int(item["size"]),
                                                          "md5": base64.b64decode(item["md5Hash"]).hex()}
            token = page.get("nextPageToken", "")
            if not token:
                break
        if all(set(files.get(name, {})) == set(PARTS) for name in volumes):
            return {"snapshot": prefix.rstrip("/"), "files": {name: files[name] for name in volumes}}
    return None


def download_volume(name, work, local_dir, md5, cloud=None):
    """One volume to its folder, continued after any break; returns "ncbi" or "cloud".

    From NCBI's server: nr.NNN.tar.gz with the MD5 pinned at the start (a file
    NCBI replaced since then is refused). With cloud (cloud_snapshot): the three
    files the dump reads, each with the MD5 of the cloud listing; an archive that
    is already whole on the disk is used as it is."""
    folder = work / "volumes" / name
    folder.mkdir(parents=True, exist_ok=True)
    archive = folder / f"{name}.tar.gz"
    if (folder / "dump.done").exists():
        return "cloud" if (folder / "dump.done").read_text().startswith("cloud") else "ncbi"
    if cloud is not None and not archive.exists() and name != cloud.get("from_ncbi"):
        archive.with_name(archive.name + ".part").unlink(missing_ok=True)
        for suffix in PARTS:
            download(f"{cloud['snapshot']}/{name}.{suffix}", folder / f"{name}.{suffix}", local_dir,
                     cloud["files"][name][suffix]["md5"], base=CLOUD)
        return "cloud"
    relative = f"blast/db/{name}.tar.gz"

    def replaced():
        if expected_md5(relative, local_dir) != md5:
            raise ReleaseChanged(f"NCBI replaced {name}.tar.gz")
    download(relative, archive, local_dir, md5, on_mismatch=replaced)
    return "ncbi"


def run(argv, **kwargs):
    result = subprocess.run(argv, **kwargs)
    if result.returncode:
        raise RuntimeError(f"Command failed ({result.returncode}): {' '.join(map(str, argv))}")
    return result


def unpack_volume(folder: Path, name: str) -> None:
    """The .pin/.phr/.psq of nr.NNN.tar.gz (nr.000 also holds the 101 GB nr.pdb: never written)."""
    wanted = {f"{name}.{suffix}" for suffix in PARTS}
    with tarfile.open(folder / f"{name}.tar.gz", mode="r|gz") as tar:
        for member in tar:
            if member.name in wanted and member.isfile():
                tar.extract(member, folder, filter="data")


def dump_volume(folder: Path, name: str, receipt: str, expected: dict | None = None) -> None:
    """Unpack one downloaded volume and write its proteins and accession tokens.

    Runs in a process of its own (prepare_volume starts this script with
    --dump-volume): unpacking and the tokens are Python work, and volumes of a
    batch would otherwise take turns in one interpreter. expected (MD5 of the
    three files in NCBI's cloud copy of this release) is checked whatever the
    files came from: an archive of NCBI's server must hold the same bytes."""
    done = folder / "dump.done"
    archive = folder / f"{name}.tar.gz"
    if archive.exists():
        unpack_volume(folder, name)
    missing = [suffix for suffix in PARTS if not (folder / f"{name}.{suffix}").exists()]
    if missing:
        raise RuntimeError(f"{folder} lacks {name}.{'/'.join(missing)}")
    for suffix, md5 in (expected or {}).items():
        if md5_file(folder / f"{name}.{suffix}") != md5:
            if not archive.exists():
                # Downloaded from the cloud with this very MD5: the file changed on the disk since.
                for part in PARTS:
                    (folder / f"{name}.{part}").unlink(missing_ok=True)
                raise RuntimeError(f"{name}.{suffix} was damaged on the disk after its download: it was removed, "
                                   "run the same command to download the volume again")
            raise RuntimeError(f"{name}.{suffix} differs from NCBI's cloud copy of this nr release: the two sources "
                               "do not hold the same files. Continue with --source ncbi.")
    with open(folder / "proteins.fa", "wb") as out:
        run([*python_command(), "-I", "-B", str(ROOT / "scripts/blastdb_volume.py"), str(folder / name)], stdout=out)
    tokens = set()
    with open(folder / "proteins.fa", "rb") as fasta:
        for line in fasta:
            if line[:1] == b">":
                for part in line[1:].rstrip(b"\n").split(b"\x01"):
                    tokens.add(part.split(b" ", 1)[0])
    (folder / "tokens.txt").write_bytes(b"\n".join(sorted(tokens)) + b"\n")
    for path in (folder / "proteins.fa", folder / "tokens.txt"):
        durable(path)
    mark(done, receipt)
    for suffix in PARTS:
        (folder / f"{name}.{suffix}").unlink()
    archive.unlink(missing_ok=True)


def prepare_volume(name, work, downloaded, md5, cloud=None):
    """Dump one downloaded volume: proteins.fa and its accession tokens.
    downloaded() waits for the volume's download and says where it came from."""
    folder = work / "volumes" / name
    if not (folder / "dump.done").exists():
        source = downloaded()
        expected = {suffix: cloud["files"][name][suffix]["md5"] for suffix in PARTS} if cloud else {}
        run([*python_command(), "-B", str(Path(__file__).resolve()), "--dump-volume", str(folder), name,
             "cloud" if source == "cloud" else md5, json.dumps(expected)])
    return folder


def cross_volume(volumes: list, work: Path, cloud: dict) -> str:
    """The volume that comes from NCBI's server to be compared with the cloud
    folder: an archive already whole on the disk, else the smallest volume not
    dumped yet; "-" when every volume left is dumped (nothing comes from the cloud)."""
    volumes = [name for name in volumes if not (work / "volumes" / name / "dump.done").exists()]
    if not volumes:
        return "-"
    ready = [name for name in volumes if (work / "volumes" / name / f"{name}.tar.gz").exists()]
    return ready[0] if ready else min(volumes, key=lambda v: sum(part["size"] for part in cloud["files"][v].values()))


def compare_with_cloud(name: str, work: Path, cloud: dict) -> None:
    """Before any cloud file is used: one whole volume of NCBI's server (its
    archive MD5 pinned at the start) must hold exactly the three files of the
    cloud folder. The archive stays for the build."""
    folder = work / "volumes" / name
    log(f"    comparing {name} of NCBI's server with the cloud copy")
    unpack_volume(folder, name)
    try:
        for suffix in PARTS:
            if md5_file(folder / f"{name}.{suffix}") != cloud["files"][name][suffix]["md5"]:
                raise RuntimeError(f"{name}.{suffix} of NCBI's server differs from the cloud folder {cloud['snapshot']}: "
                                   "the cloud copy is not used. Continue with --source ncbi.")
    finally:
        for suffix in PARTS:
            (folder / f"{name}.{suffix}").unlink(missing_ok=True)
    log(f"    {name}: the three files of NCBI's server and of the cloud folder are the same")


def written_by(argv: list, output: Path, stderr) -> None:
    """Run a program whose output file is /dev/stdout and write the file here:
    kaiju-convertNR never looks whether its writes succeed. On a full disk it loses the rest of a volume's proteins
    and still ends with 0; here a write that fails ends it, and the volume is converted again."""
    with open(output, "wb") as out:
        process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=stderr)
        try:
            shutil.copyfileobj(process.stdout, out, 1 << 20)
            process.stdout.close()
            code = process.wait()
        except BaseException:
            process.kill()
            process.wait()
            raise
    if code:
        raise RuntimeError(f"Command failed ({code}): {' '.join(map(str, argv))}")


def convert_volume(folder, subset, convert_nr, taxonomy):
    output = folder / "nr_euk.faa"
    if (folder / "convert.done").exists():
        return output
    with open(folder / "convert.log", "w") as err:
        written_by([str(convert_nr), "-m", str(taxonomy / "merged.dmp"), "-t", str(taxonomy / "nodes.dmp"),
                    "-g", str(subset), "-e", str(UTIL / "kaiju-excluded-accessions.txt"), "-a", "-o", "/dev/stdout",
                    "-l", str(UTIL / "kaiju-taxonlistEuk.tsv"), "-i", str(folder / "proteins.fa")], output, err)
    durable(output)
    mark(folder / "convert.done")
    (folder / "proteins.fa").unlink()
    return output


class Prepared:
    """<work>/kaiju_db_nr_euk.faa, one record per kaiju-convertNR record, in volume
    order, and the builder's state (<work>/state.json): what was read and the
    choices the first run made (database ID, part count, table), so a later run
    with other or no options continues the same build."""
    def __init__(self, work):
        self.path = work / "kaiju_db_nr_euk.faa"
        self.state_path = work / "state.json"
        self.state = json.loads(self.state_path.read_text()) if self.state_path.exists() else {
            "schema_version": 2, "next_volume": 0, "fasta_bytes": 0, "records": 0, "residues": 0,
            "empty_skipped": 0, "volumes": [], "complete": False}
        if self.state.get("schema_version") != 2:
            raise SystemExit(f"{self.state_path} is from an early version of this builder: use a new --work folder")
        if not self.state_path.exists():
            # such a file, e.g. of kaiju-makedb in a --work folder that holds it, was
            # cut to nothing. The state is written before the first protein, so a file without it is not this builder's.
            if self.path.exists() and self.path.stat().st_size:
                raise SystemExit(f"{self.path} is already there and no build of MetaPool wrote it: give another "
                                 "--work folder (or move the file away)")
            self.save()
        if not self.state["complete"]:
            size = self.path.stat().st_size if self.path.exists() else 0
            if size < self.state["fasta_bytes"]:
                # Never padded: the proteins already read would be zero bytes.
                raise SystemExit(f"{self.path} holds {size} bytes, the state says {self.state['fasta_bytes']}: "
                                 f"the proteins read so far are lost. Remove {work} and start again.")
            with open(self.path, "ab") as stream:  # undo an interrupted append
                stream.truncate(self.state["fasta_bytes"])

    def save(self):
        mark(self.state_path, json.dumps(self.state, indent=2))

    def append(self, faa):
        """kaiju-convertNR writes '>acc_taxid' and the letters on one line; a record
        whose letters were all outside the 20 amino acids has an empty line."""
        state = self.state
        with open(self.path, "ab") as out, open(faa, "rb") as source:
            header, letters = None, []

            def flush():
                if header is None:
                    return
                sequence = b"".join(letters)
                if not sequence:
                    state["empty_skipped"] += 1
                    return
                out.write(b">" + header + b"\n" + sequence + b"\n")
                state["records"] += 1
                state["residues"] += len(sequence)
            for line in source:
                line = line.rstrip(b"\n")
                if line.startswith(b">"):
                    flush()
                    header, letters = line[1:], []
                elif line:
                    if header is None:
                        raise RuntimeError(f"{faa}: letters before the first header")
                    letters.append(line)
            flush()
            out.flush()
            os.fsync(out.fileno())  # on the disk before the state says so
        state["fasta_bytes"] = self.path.stat().st_size


def free_bytes(path: Path) -> int:
    stat = os.statvfs(path)
    return stat.f_bavail * stat.f_frsize


def meminfo_bytes(field: str) -> int:
    return int(Path("/proc/meminfo").read_text().split(field + ":")[1].split()[0]) * 1024


def mem_total_bytes() -> int:
    return meminfo_bytes("MemTotal")


def planned(index_bytes: float, target_bytes: float) -> dict:
    plan = plan_parts(index_bytes, target_bytes, mem_total_bytes())
    if plan["parts"] > 256:
        sys.exit(f"This PC's memory would need {plan['parts']} parts, and a database has 256 at most: build it on a PC with "
                 "more memory, or give --parts")
    return plan


def convert_jobs(wanted: int, subset: Path) -> int:
    """Parallel kaiju-convertNR runs that fit the free memory: each one loads the
    batch's whole accession subset (~2.5 x the file, measured on its hash map
    entries) plus the taxonomy."""
    each = 2.5 * subset.stat().st_size + 2 * GIB
    fit = int(0.8 * meminfo_bytes("MemAvailable") // each)
    if fit < 1:
        log(f"    kaiju-convertNR needs ~{gb(each)} and less memory is free: if it stops, run again with a "
            "smaller --batch")
    return max(1, min(wanted, fit))


def beside(path: Path, databases: Path) -> bool:
    """Whether what is at `path` takes its room of the disk of the databases, which it gives back when it is deleted."""
    return path.exists() and path.stat().st_dev == databases.stat().st_dev


def windows_missing(vhdx: Path | None, inside: Path, more_inside: float) -> float:
    """Bytes missing on the Windows drive of the Linux disk (ext4.vhdx grows to the
    largest use inside Linux and never shrinks by itself); 0 outside WSL."""
    if vhdx is None:
        return 0
    stat = os.statvfs(inside)
    used_inside = (stat.f_blocks - stat.f_bfree) * stat.f_frsize
    growth = used_inside + more_inside - vhdx.stat().st_size
    host = free_bytes(vhdx.parent)
    log(f"    Windows drive of {vhdx.name}: {gb(host)} free, the Linux disk grows by up to ~{gb(max(0, growth))}")
    return max(0, growth - host)


def abort(message: str, code: int) -> None:
    """Leave at once, also with download threads running (their .part files stay)."""
    print(message, file=sys.stderr, flush=True)
    sys.stdout.flush()
    os._exit(code)


def gb(value: float) -> str:
    return f"{value / 1e9:,.0f} GB"


def extract_taxonomy(archive: Path, taxonomy: Path) -> None:
    """nodes.dmp, names.dmp, merged.dmp, published as a whole folder: a power cut
    never leaves a half-written taxonomy that a later run would use."""
    temporary = taxonomy.with_name(taxonomy.name + ".extracting")
    if temporary.exists():
        shutil.rmtree(temporary)
    temporary.mkdir()
    run(["tar", "-xzf", str(archive), "-C", str(temporary), "nodes.dmp", "names.dmp", "merged.dmp"])
    for name in ("nodes.dmp", "names.dmp", "merged.dmp"):
        durable(temporary / name)
    durable_dir(temporary)
    temporary.rename(taxonomy)
    durable_dir(taxonomy.parent)


def restore_fasta(prepared: "Prepared", staging: Path, lean: dict, databases: Path, check_disk: bool,
                  pack_tool: Path | None = None) -> None:
    """kaiju_db_nr_euk.faa back from the packed proteins of a finished split (the
    lean build removed it), for a build with another part count. The staged
    indexes are useless for that build and are removed first: the FASTA would
    not fit beside them. Written under another name and renamed when its
    SHA-256 equals the original's: an interrupted restore is never used. pack_tool: mppack does it
    for a 13-bit pack (database/native_pack.py), with the same file."""
    source = lean["split"]["source"]
    if source.get("path") is not None and Path(source["path"]) != prepared.path:
        # Another work folder's build is staged at this destination: its proteins would be written over this
        # folder's FASTA, and the build would go on with the other one's records.
        sys.exit(f"{staging} holds a build of {source['path']}, not of {prepared.path}. Go on with that build, "
                 f"or choose another --db-id (or remove {staging} by hand)")
    if (prepared.path.exists() and prepared.path.stat().st_size == source["size_bytes"]
            and sha256_file(prepared.path) == source["sha256"]):     # the packed proteins are deleted for it
        return  # not released yet, or restored by an earlier run
    prepared.path.unlink(missing_ok=True)
    for name in ("indices", "prepared"):
        shutil.rmtree(staging / name, ignore_errors=True)
    temporary = prepared.path.with_name(prepared.path.name + ".restoring")
    temporary.unlink(missing_ok=True)
    if check_disk and free_bytes(prepared.path.parent) < source["size_bytes"] + GIB:
        sys.exit(f"Not enough disk to write the proteins again: {gb(source['size_bytes'])} needed, "
                 f"{gb(free_bytes(prepared.path.parent))} free on {prepared.path.parent}")
    log(f"    writing {prepared.path} again from {staging / 'proteins'}")
    ids = [part["id"] for part in lean["split"]["parts"]]
    # mppack restore replays the v1 rule; a pack split again by v2 is restored by the Python
    native = pack_tool is not None and lean["split"].get("partition_rule") == PARTITION_V1
    restored = (native_pack.restore(pack_tool, staging / "proteins", ids, temporary) if native
                else restore_prepared_fasta(staging / "proteins", ids, temporary))
    if restored["sha256"] != source["sha256"] or restored["bytes"] != source["size_bytes"]:
        temporary.unlink()
        sys.exit(f"The proteins written from {staging / 'proteins'} differ from the original FASTA: the packed "
                 f"proteins are damaged. Remove {prepared.path.parent} and {staging} and start again.")
    durable(temporary)
    temporary.replace(prepared.path)
    durable_dir(prepared.path.parent)


LOCK = TARGET = None  # held until the process ends


def hold_destination(destination: Path):
    """One builder per database: the lock of the --work folder does not stop a second one with
    another folder and the same database, which would have removed the first one's staging. The small file stays."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    lock = open(destination.parent / f".{destination.name}.building.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit(f"Another builder is already making {destination}. Nothing was started.")
    return lock


def main():
    global LOCK, TARGET
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--work", type=Path, default=Path.home() / "nr_euk_build",
                     help="temporary files; the same disk as the runtime (default ~/nr_euk_build)")
    cli.add_argument("--db-id", type=database_id, help="database ID (default nr_euk_<date of the nr release>; kept for later runs)")
    cli.add_argument("--runtime", type=Path, help="MetaPool WSL runtime (default: the newest ~/metapool-wsl-runtime-v*)")
    cli.add_argument("--databases", type=Path,
                     help="where the database is published (default <runtime>/databases, the window's list; "
                          "kept for later runs)")
    cli.add_argument("--dbtools", type=Path, default=TOOLS / "kaiju" / kaiju_pins.DBTOOLS_TOOLS,
                     help="package with kaiju-convertNR")
    # accfilter only (any build): the newest installed one (v7; a computer with older packages has an
    # older one)
    cli.add_argument("--mpmem", type=Path, default=next(
        (path for path in (TOOLS / f"metapool/mpmem-v{n}/bin/mpmem"
                           for n in ("7-linux-ubuntu24-v2", *(f"{n}-linux-ubuntu24-v1" for n in (7, 6, 5, 4, 3, 2)))) if path.exists()),
        TOOLS / "metapool/mpmem-v7-linux-ubuntu24-v2/bin/mpmem"))
    cli.add_argument("--table", choices=tuple(TABLES), help="accession table (default full; kept for later runs)")
    cli.add_argument("--source", choices=("ncbi", "cloud"),
                     help="where the volumes come from: NCBI's server (default) or NCBI's copy in Google Cloud, "
                          "usually much faster (the same release, every file checked by MD5). May be changed "
                          "between runs of one build; kept for later runs")
    cli.add_argument("--threads", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    cli.add_argument("--batch", type=int, default=16, help="volumes per pass over the accession table")
    cli.add_argument("--downloads", type=int, default=4, help="parallel downloads")
    cli.add_argument("--prefetch", type=int, default=16, help="volumes downloaded ahead of the batch being processed")
    cli.add_argument("--convert-jobs", type=int, default=6,
                     help="parallel kaiju-convertNR runs at most (fewer when the memory is short)")
    cli.add_argument("--target-ram-gb", type=float,
                     help="memory (GiB) of the PC that will run the analyses (default: this PC)")
    cli.add_argument("--parts", type=int,
                     help="number of parts instead of the memory plan. The first run's count is kept for later "
                          "runs; another count given later starts the indexes again")
    cli.add_argument("--volumes", help="only these volume numbers, e.g. 1,100 (tests; not a complete database)")
    cli.add_argument("--local-downloads", help="folder with already downloaded files (with .md5), used if present")
    cli.add_argument("--keep-downloads", action="store_true", help="keep the accession table after the volumes")
    cli.add_argument("--vhdx", type=Path, help="the Linux disk file seen from WSL, e.g. /mnt/g/MetaPool/wsl/ext4.vhdx "
                     "(found by itself in WSL): the check also counts free space on its Windows drive")
    # three letters per 13 bits is the only format of new builds; a build an early
    # version started in plain residues goes on in its own format (its staged state says so).
    cli.add_argument("--residues", choices=("packed",),
                     help="packed proteins: three letters per 13 bits (the only format)")
    cli.add_argument("--skip-disk-check", action="store_true")
    args = cli.parse_args()
    if args.parts is not None and not 1 <= args.parts <= 256:
        sys.exit("--parts must be from 1 to 256")
    if args.vhdx is not None and not args.vhdx.is_file():
        sys.exit(f"--vhdx {args.vhdx} is not a file")
    if args.vhdx is None and in_wsl() and not args.skip_disk_check:
        # The Linux disk may be allowed to grow beyond its Windows drive: a full
        # drive stops the Linux system in the middle of a write.
        args.vhdx = linux_disk_file()
        if args.vhdx is None:
            sys.exit("The file of the Linux disk (ext4.vhdx) was not found, so the free space on its Windows drive "
                     "cannot be checked. Give it: --vhdx /mnt/<drive>/<folder>/ext4.vhdx (the folder is BasePath in "
                     "docs/nr_euk_build.md), or --skip-disk-check.")
    use_hash_store(default_hash_store())

    runtime = args.runtime or next(reversed(complete_runtimes(Path.home())), None)
    if runtime is None:
        sys.exit("No MetaPool runtime in the home folder: install MetaPool first, or give --runtime")
    worker = json.loads((runtime / "worker-manifest.json").read_text(encoding="utf-8"))
    engine = EngineRegistry(Path(worker["engines_root"])).pin(UPSTREAM)
    convert_nr = args.dbtools / "bin/kaiju-convertNR"
    for tool in (convert_nr, args.mpmem):
        if not tool.exists():
            sys.exit(f"Missing {tool}: install the MetaPool Linux packages (dbtools, mpmem) or give its path")
    work = args.work.absolute()
    downloads, taxonomy = work / "downloads", work / "taxonomy"
    for folder in (work, downloads):
        folder.mkdir(parents=True, exist_ok=True)
    # One builder per work folder: a second one would cut the FASTA the first is writing.
    LOCK = open(work / "build.lock", "w")
    try:
        fcntl.flock(LOCK, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit(f"Another builder is already running on {work} (its window is open, or see ~/nr_euk_build.log). "
                 "Nothing was started.")

    fetch(METADATA, downloads / "nr-prot-metadata.json", args.local_downloads, verify=False)
    metadata = json.loads((downloads / "nr-prot-metadata.json").read_text())
    release = metadata.get("last-updated", "unknown")
    prepared = Prepared(work)
    state = prepared.state
    # The first run's choices are the build's: a later run without them (a double
    # click after a shutdown) continues the same database.
    chosen = {"db_id": args.db_id or ("nr_euk_" + ("partial_" if args.volumes else "") + release[:10].replace("-", "_")),
              "databases": str((args.databases or runtime / "databases").absolute()),
              "table": args.table or "full", "volumes": args.volumes, "residues": args.residues or "packed"}
    if "options" not in state:
        state["options"] = chosen
        prepared.save()
    options = state["options"]
    if "residues" not in options:
        # A build started by an early version: a staged (plain) split and its finished
        # indexes keep their format; without a staging the 13-bit default applies.
        staged = lean_staging(Path(options["databases"]) / options["db_id"]) / "lean_state.json"
        options["residues"] = args.residues or ("plain" if staged.exists() and "residue_encoding" not in
                                                json.loads(staged.read_text()).get("identity", {}) else "packed")
        prepared.save()
    for key, given in (("db_id", args.db_id), ("databases", args.databases and str(args.databases.absolute())),
                       ("table", args.table), ("volumes", args.volumes), ("residues", args.residues)):
        if given is not None and given != options[key]:
            sys.exit(f"{work} holds a build with {key} = {options[key]!r}, not {given!r}: continue it without this "
                     "option, or give another --work folder for another build")
    if options["volumes"] != args.volumes:
        sys.exit(f"{work} holds a build of the volumes {options['volumes']!r}: give the same --volumes or another --work")
    if args.parts and state.get("parts") != args.parts:
        state["parts"] = args.parts  # kept at once: a shutdown before the build must not lose the choice
        prepared.save()
    db_id, table_kind = options["db_id"], options["table"]
    encoding = PACKED if options["residues"] == "packed" else PLAIN
    databases = Path(options["databases"])
    databases.mkdir(exist_ok=True)
    if os.stat(work).st_dev != os.stat(databases).st_dev:
        log(f"Note: {work} and {databases} are on different disks; the check below counts the runtime's disk")
    destination = databases / db_id
    TARGET = hold_destination(destination)
    report_path = work / f"build_nr_euk.{db_id}.json"
    report = None
    if report_path.exists():
        try:
            report = json.loads(report_path.read_text())
        except ValueError:
            log(f"    {report_path} is damaged: a new report is started")
    if not isinstance(report, dict) or "steps" not in report:
        report = {"schema_version": 1, "db_id": db_id, "nr_release": release,
                  "started": time.strftime("%Y-%m-%d %H:%M:%S"), "steps": {}}

    def save():
        mark(report_path, json.dumps(report, indent=2) + "\n")
    if destination.exists():
        (destination / "lean_state.json").unlink(missing_ok=True)  # a power cut right after publication
        sys.exit(f"{destination} already exists: the database is built (or choose another --db-id)")
    volumes = [Path(url).name.removesuffix(".tar.gz") for url in metadata["files"]]
    if args.volumes:
        wanted = {f"nr.{int(v):03d}" for v in args.volumes.split(",")}
        volumes = [v for v in volumes if v in wanted]
        if len(volumes) != len(wanted):      # a number of nobody's volume (a slip of the keys) built the rest
            sys.exit(f"This nr release has no volume {', '.join(sorted(wanted - set(volumes)))}: it holds "
                     f"{len(metadata['files'])} volumes, numbered from 000")
    log(f"nr of {release}: {metadata['number-of-sequences']:,} proteins, {metadata['number-of-letters']:,} letters, "
        f"{len(volumes)} volumes -> {db_id}")

    if not state["complete"] and not args.skip_disk_check:
        letters = metadata["number-of-letters"] * EUK_SHARE_HIGH * (len(volumes) / len(metadata["files"]))
        records = metadata["number-of-sequences"] * EUK_SHARE_HIGH * (len(volumes) / len(metadata["files"]))
        parts = state.get("parts") or planned(letters * INDEX_PER_LETTER,
                                              (args.target_ram_gb or mem_total_bytes() / GIB) * GIB)["parts"]
        need = disk_need_bytes(int(letters), int(records), parts, encoding)
        written = state["fasta_bytes"] + sum(
            path.stat().st_size for path in (work / "volumes").rglob("*") if path.is_file())
        if not beside(work, databases):
            written = 0
        missing = need["peak"] - written - free_bytes(databases)
        log(f"Disk: the build needs up to ~{gb(need['peak'])} at its peak (upper estimate, {parts} parts), "
            f"{gb(free_bytes(databases))} free on {databases}")
        if missing > 0:
            sys.exit(f"Not enough disk: ~{gb(missing)} more is needed (or --skip-disk-check)")
        missing = windows_missing(args.vhdx, databases, need["peak"] - written)
        if missing > 0:
            sys.exit(f"Not enough space on the Windows drive of the Linux disk: ~{gb(missing)} more is needed")

    def release_changed(error):
        abort(f"{error}. This build reads nr of {release}, and one database must be one nr release: remove {work} "
              "and start again (if NCBI is still replacing the files, in a few hours).", 3)

    # 1. Downloads
    fetch("pub/taxonomy/taxdump.tar.gz", downloads / "taxdump.tar.gz", args.local_downloads)
    if not taxonomy.is_dir():
        extract_taxonomy(downloads / "taxdump.tar.gz", taxonomy)
    if "taxdump_md5" not in state:  # of the file used, not of today's file at NCBI
        state["taxdump_md5"] = md5_file(downloads / "taxdump.tar.gz")
        prepared.save()
    table = downloads / Path(TABLES[table_kind]).name

    # 2. Volumes -> kaiju_db_nr_euk.faa. Downloads run ahead of the processing
    # (the line is the slow part): the table and the first volumes together,
    # then up to --prefetch volumes beyond the batch being processed.
    if not state["complete"]:
        if "volume_md5" not in state:
            try:
                state["volume_md5"] = pin_volumes(volumes, release, args.local_downloads)
            except ReleaseChanged as error:
                release_changed(error)
            prepared.save()
        pins = state["volume_md5"]
        for old in sorted((work / "volumes").glob("nr.*")) if (work / "volumes").exists() else []:
            if old.name in volumes[:state["next_volume"]]:
                shutil.rmtree(old)  # appended before a break, not yet removed
        if args.source and state.get("source") != args.source:
            state["source"] = args.source
            prepared.save()
        cloud = None
        if state.get("source") == "cloud":
            if "cloud" not in state:
                log("    looking for this nr release in NCBI's Google Cloud folders")
                found = cloud_snapshot(metadata)
                if found is None:
                    sys.exit(f"NCBI's Google Cloud folders do not hold nr of {release} (with an MD5 for every file): "
                             "continue with --source ncbi")
                state["cloud"] = found
                prepared.save()
            cloud = state["cloud"]
            log(f"    volumes come from NCBI's Google Cloud folder {cloud['snapshot']}"
                + ("" if cloud.get("checked") else " after one volume of NCBI's server is compared with it"))
        downloader = concurrent.futures.ThreadPoolExecutor(max(1, args.downloads))
        futures = {}

        def ahead(upto):
            for name in volumes[state["next_volume"]:upto]:
                if name not in futures:
                    futures[name] = downloader.submit(download_volume, name, work, args.local_downloads, pins[name], cloud)
        try:
            table_ready = downloader.submit(fetch, TABLES[table_kind], table, args.local_downloads)
            if cloud is not None and not cloud.get("checked"):
                cloud["from_ncbi"] = cross_volume(volumes[state["next_volume"]:], work, cloud)
                prepared.save()
            ahead(args.batch + args.prefetch)
            if cloud is not None and not cloud.get("checked"):
                # Cloud downloads already run; no cloud file is read before this comparison.
                name = cloud["from_ncbi"]
                if name != "-":
                    if name not in futures:
                        futures[name] = downloader.submit(download_volume, name, work, args.local_downloads, pins[name], cloud)
                    futures[name].result()
                    compare_with_cloud(name, work, cloud)
                cloud["checked"] = name
                prepared.save()
            decompress = ["pigz", "-dc"] if shutil.which("pigz") else ["gzip", "-dc"]
            jobs = max(1, min(args.batch, args.threads))
            while state["next_volume"] < len(volumes):
                # The cloud folder never changes; NCBI's server replaces its files with every release.
                if cloud is None and current_metadata(args.local_downloads)[0].get("last-updated") != release:
                    raise ReleaseChanged("NCBI published a new nr while the volumes were read")
                start = state["next_volume"]
                batch = volumes[start:start + args.batch]
                ahead(start + args.batch + args.prefetch)
                log(f"2/5 Volumes {batch[0]}..{batch[-1]} ({start + 1}-{start + len(batch)} of {len(volumes)})")
                with concurrent.futures.ThreadPoolExecutor(jobs) as pool:
                    folders = list(pool.map(lambda v: prepare_volume(v, work, futures[v].result, pins[v], cloud), batch))
                subset, tokens, marker = work / "batch-subset.tsv", work / "batch-tokens.txt", work / "batch-subset.done"
                if not marker.exists() or marker.read_text() != " ".join(batch):  # reused after an interruption
                    marker.unlink(missing_ok=True)
                    with open(tokens, "wb") as out:
                        for folder in folders:
                            out.write((folder / "tokens.txt").read_bytes())
                    table_ready.result()
                    log(f"    reading the accession table for {len(batch)} volumes")
                    with open(subset, "wb") as out, open(work / "accfilter.log", "a") as err:
                        reader = subprocess.Popen([*decompress, str(table)], stdout=subprocess.PIPE)
                        run([str(args.mpmem), "accfilter", "--tokens", str(tokens), "--format", table_kind],
                            stdin=reader.stdout, stdout=out, stderr=err)
                        reader.stdout.close()
                        if reader.wait():
                            raise RuntimeError("Could not read the accession table")
                    durable(subset)
                    mark(marker, " ".join(batch))
                with concurrent.futures.ThreadPoolExecutor(convert_jobs(min(jobs, args.convert_jobs), subset)) as pool:
                    converted = list(pool.map(lambda f: convert_volume(f, subset, convert_nr, taxonomy), folders))
                for name, folder, faa in zip(batch, folders, converted):
                    prepared.append(faa)
                    state["next_volume"] += 1
                    if (folder / "dump.done").read_text().startswith("cloud"):
                        state["volumes"].append({"name": name, "source": f"{CLOUD}/{cloud['snapshot']}" if cloud else "cloud",
                                                 "md5": {suffix: part["md5"] for suffix, part in
                                                         (cloud or state["cloud"])["files"][name].items()}})
                    else:
                        state["volumes"].append({"name": name, "md5": pins[name]})
                    prepared.save()  # before removing the volume: a resume never loses it
                    shutil.rmtree(folder)
                log(f"    {state['records']:,} proteins, {state['residues']:,} letters, FASTA {gb(state['fasta_bytes'])}")
            table_ready.result()
            if "accession_table" not in state:  # of the file used, not of today's file at NCBI
                state["accession_table"] = {"kind": table_kind, "file": TABLES[table_kind], "md5": md5_file(table)}
        except ReleaseChanged as error:
            release_changed(error)
        except BaseException as error:
            # Downloads still running in threads would keep the process alive; what
            # they downloaded is kept (.part) and the same command continues it.
            if isinstance(error, KeyboardInterrupt):
                abort("Stopped. Run the same command to continue.", 130)
            if not isinstance(error, SystemExit):
                traceback.print_exc()
            abort(f"Stopped: {error}. Run the same command to continue.", 1)
        downloader.shutdown()
        for leftover in ("batch-subset.tsv", "batch-tokens.txt", "batch-subset.done"):
            (work / leftover).unlink(missing_ok=True)
        state["complete"] = True
        prepared.save()
    if not args.keep_downloads and table.exists():
        table.unlink()
        log(f"    removed the accession table {table}")
    report["steps"]["proteins"] = {key: state[key] for key in ("records", "residues", "empty_skipped", "fasta_bytes")}
    save()

    # 3. Parts. Kept from the first run; only an explicit other --parts replaces a
    # staged build (never the memory plan of a later run: the memory setting or the
    # options of a double click may differ).
    staging = lean_staging(destination)
    state_file = staging / "lean_state.json"
    lean = json.loads(state_file.read_text()) if state_file.exists() else None
    split_done = lean is not None and "split" in lean
    if not split_done and (not prepared.path.exists() or prepared.path.stat().st_size != state["fasta_bytes"]):
        sys.exit(f"{prepared.path} is missing or not the {state['fasta_bytes']} bytes that were read, and no finished "
                 f"split holds the proteins: remove {work}" + (f" and {staging}" if staging.exists() else "")
                 + " and start again.")
    target = (args.target_ram_gb or mem_total_bytes() / GIB) * GIB
    plan = None
    parts = args.parts or state.get("parts") or (lean["identity"]["part_count"] if lean else None)
    if parts is None:
        plan = planned(state["residues"] * INDEX_PER_LETTER, target)
        parts = plan["parts"]
    log(f"3/5 nr_euk: {state['records']:,} proteins, {state['residues']:,} letters; index ~{gb(state['residues'] * INDEX_PER_LETTER)}. "
        f"Parts: {parts}" + (f" (for {target / GIB:.0f} GiB analysis PCs, built here with {mem_total_bytes() / GIB:.0f} GiB; "
                             f"limited by {plan['limited_by']})" if plan else " (as chosen before or given)"))
    if state.get("parts") != parts:
        state["parts"] = parts  # before anything is removed: a later run goes on with this count
        prepared.save()
    staged_encoding = lean["identity"].get("residue_encoding", PLAIN) if lean is not None else None
    if lean is not None and (lean["identity"]["part_count"] != parts or staged_encoding != encoding):
        finished = len(lean.get("parts_done", {}))
        log(f"    the staged build has {lean['identity']['part_count']} parts ({finished} finished indexes), "
            f"residues {'13-bit' if staged_encoding == PACKED else 'plain'}: it is replaced by a build with "
            f"{parts} parts, residues {'13-bit' if encoding == PACKED else 'plain'}")
        if split_done:
            restore_fasta(prepared, staging, lean, databases, not args.skip_disk_check,
                          pack_tool=native_pack.find(engine) if staged_encoding == PACKED else None)
        shutil.rmtree(staging)
        lean = None
    need = disk_need_bytes(state["residues"], state["records"], parts, encoding)
    report["steps"]["plan"] = {"parts": parts, "memory_plan": plan, "disk_need_bytes": need,
                               "residue_encoding": encoding}
    save()
    if not args.skip_disk_check and lean is None:
        # the FASTA is part of the peak: its room counts when it lies on the same disk (it was counted on any)
        fasta = state["fasta_bytes"] if beside(prepared.path, databases) else 0
        have = free_bytes(databases) + fasta
        log(f"    disk: peak ~{gb(need['peak'])}, published ~{gb(need['published'])}; free with the FASTA {gb(have)}")
        if need["peak"] > have:
            sys.exit(f"Not enough disk: ~{gb(need['peak'] - have)} more is needed for {parts} parts "
                     "(more parts need a little less: --parts)")
        missing = windows_missing(args.vhdx, databases, need["peak"] - fasta)
        if missing > 0:
            sys.exit(f"Not enough space on the Windows drive of the Linux disk: ~{gb(missing)} more is needed")

    # 4. Build
    def check_package(root: Path, database: dict) -> None:
        if database["record_count"] != state["records"] or database["protein_residues"] != state["residues"]:
            raise PackageRefused("The database does not contain exactly the proteins of the volumes")
        log("4/5 Checking every part for the Kaiju last-letter bug")
        probes = {}
        for part in database["parts"]:
            probes[part["id"]] = probe(engine, root / "nodes.dmp", part_sequences(root, database, part),
                                       root / part["index"], work)
            if not probes[part["id"]]["all_full_length"]:
                report["steps"]["probe"] = probes
                save()
                raise PackageRefused(f"Part {part['id']} fails the last-letter probe {probes[part['id']]['lengths']}: "
                                     f"run again with --parts {parts + 1} (docs/kaiju_last_letter_bug.md)")
        report["steps"]["probe"] = probes
        save()

    receipts = {"kind": "ncbi-nr-blast-volumes", "nr_release": release, "volumes": state["volumes"],
                "complete": not options["volumes"], "accession_table": state.get("accession_table"),
                "taxdump_md5": state.get("taxdump_md5"), "empty_proteins_left_out": state["empty_skipped"],
                "cloud": {key: state["cloud"][key] for key in ("snapshot", "checked")} if "cloud" in state else None,
                "filter": ("kaiju-convertNR -a -l kaiju-taxonlistEuk.tsv -e kaiju-excluded-accessions.txt "
                           f"(Kaiju {kaiju_pins.VERSION})"),
                "tools": {"kaiju-convertNR": sha256_file(args.dbtools / "libexec/kaiju-convertNR")
                          if (args.dbtools / "libexec/kaiju-convertNR").exists() else sha256_file(convert_nr),
                          "blastdb_volume.py": sha256_file(ROOT / "scripts/blastdb_volume.py"),
                          "mpmem": sha256_file(args.mpmem)}}
    log(f"4/5 Building {db_id}: {parts} parts, {args.threads} threads (the FASTA is removed after the split)")
    started = time.monotonic()
    try:
        build_database_lean(engine, prepared.path, taxonomy / "nodes.dmp", destination, db_id, parts,
                            threads=args.threads, names=taxonomy / "names.dmp", release_source=True,
                            source_provenance=receipts, expected_counts=(state["records"], state["residues"]),
                            on_progress=lambda message: log("    " + message), before_publication=check_package,
                            residue_encoding=encoding)
    except EngineError as error:
        if isinstance(error.__cause__, PackageRefused):
            sys.exit(f"{error.__cause__}. Nothing was published.")
        raise
    report["steps"]["build"] = {"parts": parts, "seconds": round(time.monotonic() - started)}
    save()

    # 5. Pin
    log("5/5 Pinning every file as a job does (kept in the hash store)")
    pin = DatabaseCatalog.pin(destination, engine)
    database_packed_reference(pin.protein_pack, pin.replay_sources[0][1], tuple(part.part_id for part in pin.parts))
    database = json.loads((destination / "database.json").read_text(encoding="utf-8"))
    report["steps"]["database"] = {"path": str(destination), "parts": len(database["parts"]),
                                   "records": database["record_count"], "letters": database["protein_residues"],
                                   "bytes": sum(path.stat().st_size for path in destination.rglob("*") if path.is_file())}
    report["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
    report["database_json_sha256"] = sha256_file(destination / "database.json")
    save()
    log(f"    Done: {destination} ({len(database['parts'])} parts, {gb(report['steps']['database']['bytes'])}). "
        f"Report: {report_path}. {work} can be removed.")


if __name__ == "__main__":
    if len(sys.argv) == 6 and sys.argv[1] == "--dump-volume":  # the child process of prepare_volume
        dump_volume(Path(sys.argv[2]), sys.argv[3], sys.argv[4], json.loads(sys.argv[5]))
    else:
        sys.exit(stoppable(main, "Stopped. Run the same command to continue."))
