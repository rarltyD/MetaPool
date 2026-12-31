"""Pack the pinned native Linux packages a new PC needs into one offline archive.

Run inside the MetaPool WSL distribution as the account that owns the packages.
Reads only: the three engine builds the runtime uses (upstream, MEM lengths v4, Greedy frontier v7), the Kaiju helper
tools, KronaTools, the MEM coordinator (mpmem), the Greedy coordinator (mpgreedy), the .fmi protein restorer (mpfmi),
the pack tool (mppack), kaiju-convertNR (database building), Bowtie2 (MetaCleaner), VSEARCH, cutadapt and ITSx (MetaGenus), fastp (the
trimming).
Every package is verified against its own manifest first; the archive and a lock file with the manifest hashes are
written to a new destination folder. What is changed here or in those packages is named in docs/third_party.md too.
"""
import argparse
import json
from pathlib import Path
import sys
import tarfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from metapool.engines.kaiju.registry import EngineRegistry, sha256_file
from metapool import kaiju_pins
from metapool.results.kaiju_outputs import PinnedPackage

BUILDS = {"upstream": kaiju_pins.UPSTREAM_BUILD,
          "mem": kaiju_pins.MEM_LENGTHS_BUILD,
          "greedy": kaiju_pins.GREEDY_FRONTIER_BUILD}
TOOLS = {"helpers": ("tools/kaiju/" + kaiju_pins.HELPERS_TOOLS, "tools.json", "kaiju-helper-tools"),
         "krona": ("tools/krona/2.8.1-metapool-v1", "krona.json", "krona-tools"),
         "mpmem": ("tools/metapool/mpmem-v7-linux-ubuntu24-v2", "tools.json", "metapool-native-tools"),
         "mpgreedy": ("tools/metapool/mpgreedy-v12-linux-ubuntu24-v2", "tools.json", "metapool-native-tools"),
         "mpfmi": ("tools/metapool/mpfmi-v2-linux-ubuntu24-v2", "tools.json", "metapool-native-tools"),
         # the packed proteins of the disk-saving build in native code
         "mppack": ("tools/metapool/mppack-v2-linux-ubuntu24-v2", "tools.json", "metapool-native-tools"),
         "dbtools": ("tools/kaiju/" + kaiju_pins.DBTOOLS_TOOLS, "tools.json", "kaiju-db-tools"),
         # Bowtie2 for MetaCleaner (host read removal), scripts/build_bowtie2.py
         "bowtie2": ("tools/bowtie2/bowtie2-2.5.5-linux-ubuntu24-v1", "tools.json", "bowtie2-tools"),
         # the programs of MetaGenus, scripts/build_vsearch.py, build_cutadapt.py and build_itsx.py (for the ITS of fungi)
         "vsearch": ("tools/vsearch/vsearch-2.33.0-linux-ubuntu24-v1", "tools.json", "vsearch-tools"),
         "cutadapt": ("tools/cutadapt/cutadapt-5.2-cp312-linux-v1", "tools.json", "cutadapt-tools"),
         "itsx": ("tools/itsx/itsx-1.1.3-hmmer-3.4-linux-ubuntu24-v1", "tools.json", "itsx-tools"),
         # fastp, which trims the reads («Trim…», `metapool trim`), scripts/build_fastp.py
         "fastp": ("tools/fastp/fastp-1.4.0-linux-ubuntu24-v1", "tools.json", "fastp-tools")}
ARCHIVE = "metapool-linux-packages-v21.tar"  # another set of packages takes the next number


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--store", type=Path, default=Path.home() / ".local/share/metapool")
    cli.add_argument("--destination", type=Path, required=True)
    args = cli.parse_args()
    store = args.store.resolve(strict=True)
    destination = args.destination
    destination.mkdir(parents=True, exist_ok=False)
    registry = EngineRegistry(store / "engines/kaiju")
    lock = {"schema_version": 1, "archive": ARCHIVE, "builds": BUILDS, "engines": {}, "tools": {}}
    members = []
    for build in BUILDS.values():
        pin = registry.pin(build)
        pin.verify()
        lock["engines"][build] = pin.manifest_hash
        members.append("engines/kaiju/" + build)
    for key, (relative, manifest, kind) in TOOLS.items():
        root = store / relative
        PinnedPackage(root, manifest, sha256_file(root / manifest), kind).verify()
        lock["tools"][key] = {"path": relative, "manifest": manifest, "kind": kind,
                              "manifest_sha256": sha256_file(root / manifest)}
        members.append(relative)

    def normalize(info):
        if info.issym() or info.islnk():
            raise ValueError("Packages cannot contain links: " + info.name)
        info.uid = info.gid = 0
        info.uname = info.gname = "root"
        return info

    with tarfile.open(destination / ARCHIVE, "x", format=tarfile.PAX_FORMAT) as tar:
        for member in members:
            for path in [store / member, *sorted((store / member).rglob("*"))]:
                tar.add(path, arcname=path.relative_to(store).as_posix(), recursive=False, filter=normalize)
    digest = sha256_file(destination / ARCHIVE)
    lock.update(archive_sha256=digest, archive_size_bytes=(destination / ARCHIVE).stat().st_size)
    (destination / "linux-packages-lock.json").write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"passed": True, "archive_sha256": digest, "members": members}))


if __name__ == "__main__":
    main()
