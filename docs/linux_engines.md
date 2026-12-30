# Reproducible Linux builds of Kaiju

`scripts/build_linux_engines.py` builds the Kaiju engine packages that the MetaPool worker runs. It needs native Linux
Python 3.10+ and, on Ubuntu, `build-essential`, `zlib1g-dev`, `git` and `python3` (GCC/G++, GNU make, libc and zlib
headers). It installs no OS packages and downloads no databases.

```bash
python3 scripts/build_linux_engines.py --variant upstream --jobs 2
python3 scripts/build_linux_engines.py --variant mem-lengths-v1 --jobs 2 --build-id 1.10.3-mem-lengths-v1-linux-ubuntu24-v1
python3 scripts/build_linux_engines.py --variant mem-lengths-v2 --jobs 2 --build-id 1.10.3-mem-lengths-v2-linux-ubuntu24-v1
python3 scripts/build_linux_engines.py --variant greedy-frontier-v3 --jobs 2 --build-id 1.10.3-greedy-frontier-v3-linux-ubuntu24-v1
python3 scripts/build_linux_engines.py --variant greedy-frontier-v4 --jobs 2 --build-id 1.10.3-greedy-frontier-v4-linux-ubuntu24-v1
python3 scripts/build_linux_engines.py --variant greedy-frontier-v5 --jobs 2 --build-id 1.10.3-greedy-frontier-v5-linux-ubuntu24-v1
python3 scripts/build_linux_engines.py --variant mem-lengths-v3 --jobs 2 --build-id 1.10.3-mem-lengths-v3-linux-ubuntu24-v1
python3 scripts/build_linux_engines.py --variant greedy-frontier-v6 --jobs 2 --build-id 1.10.3-greedy-frontier-v6-linux-ubuntu24-v1
python3 scripts/build_linux_engines.py --variant mem-lengths-v4 --jobs 2 --build-id 1.10.3-mem-lengths-v4-linux-ubuntu24-v3
python3 scripts/build_linux_engines.py --variant greedy-frontier-v7 --jobs 2 --build-id 1.10.3-greedy-frontier-v7-linux-ubuntu24-v3
```

| Variant | Patchset | Extra |
|---|---|---|
| `upstream` | none | the reference |
| `mem-lengths-v1` | `global-search-mem-lengths-v1` | `-W` / `-Q` checked at build time |
| `mem-lengths-v2` | `global-search-mem-lengths-v2` | v1 plus `-Y`, MEM in one pass per part; `-W` / `-Q` / `-Y` checked |
| `greedy-frontier-v3` | `global-search-greedy-frontier-v3` | `-P`, plus the worker `kaiju-frontier` (`--protocol` must print `kaiju-greedy-frontier-v3`) |
| `greedy-frontier-v4` | `global-search-greedy-frontier-v4` | v3's patch and answers; the worker answers a batch of requests in several threads (`--protocol` must print `kaiju-greedy-frontier-v4`) |
| `greedy-frontier-v5` | `global-search-greedy-frontier-v5` | v4's patch and answers; a thread searches the suffix shared by consecutive B words once, and `--prefetch NEXT` reads the next part into the free memory's page cache (`--protocol` must print `kaiju-greedy-frontier-v5`) |
| `mem-lengths-v3` | `global-search-mem-lengths-v3` | v2's patch, with each part's index read in place from its file (`-W` / `-Q` / `-Y` checked, and the protocol `kaiju-index-in-place-v1`) |
| `greedy-frontier-v6` | `global-search-greedy-frontier-v6` | v5's answers; the index read in place, as in `mem-lengths-v3` (`--protocol` must print `kaiju-greedy-frontier-v6`) |
| `mem-lengths-v4` | `global-search-mem-lengths-v4` | v3, and the places lost with the last suffix-array checkpoint found again (the protocol `kaiju-index-last-checkpoint-v1`). In use |
| `greedy-frontier-v7` | `global-search-greedy-frontier-v7` | v6 with the same correction (`--protocol` must print `kaiju-greedy-frontier-v7`). In use |

The release ships these packages in the pinned Linux bundle (`scripts/build_linux_bundle.py`); a user does not build
them.

## Sources

Before building, the source archive and all 134 pinned upstream files are checked (`source-lock.json`, commit
`a36cd21d1c04d17a4f7e3744c17e8e8508e69e3b`). Only these files are copied, CRLF normalised to LF; old objects and
binaries from `vendor/` never reach the build tree. `vendor/kaiju-1.10.3` stays unchanged. For each patch the commit,
the SHA-256 of the patch file and the SHA-256 of each base and patched file are checked.

## Build

GNU make first runs `make -C bwt all`, then `make -f makefile kaiju kaiju-mergeOutputs` in a separate copy of
`src`. BWT comes first because upstream passes `MAKECMDGOALS` to the bwt sub-make, which has no `kaiju` target. The
upstream top-level `make all` is not used: it also links `kaiju-multi`, which is not part of the package. No makefile
is edited; compile and link flags stay upstream. The frontier worker is built separately on the same upstream BWT
objects.

## The package

- Roles: `kaiju`, `mergeOutputs`, `mkbwt`, `mkfmi`, and `frontier` for Greedy. The ELF binaries live in `libexec/`;
  `bin/` holds small shell wrappers with the original Kaiju CLI. A wrapper calls the package's own copy of the glibc
  loader with `--library-path runtime` and clears `LD_PRELOAD`, `LD_LIBRARY_PATH`, `LD_AUDIT` and `GLIBC_TUNABLES`.
  Every ELF, the loader and the libraries `ldd` found are copied into the package and pinned in `runtime_files`;
  `EnginePin.verify()` notices any change.
- The Linux kernel and `/bin/sh` (with `dirname`, `cd`, `pwd`) remain OS dependencies; the WSL system is pinned by the
  worker, not by the package.
- `engine.json` records the version, the full commit, the patchset, the platform, the toolchain and package
  versions and every hash. The format `kaiju-native-LP64-le-v1.10.3` describes the 64-bit little-endian layout; it
  does not promise that indexes from another platform load.
- After the build the package is pinned and its CLI inspected for real (the version, the required options, the
  frontier protocol); the raw answers are kept in `runtime/cli-observation.json`. The package is published only if
  this passes. A CLI inspection is not a check of equivalence ([equivalence_report.md](equivalence_report.md)).
- The package keeps the GPLv3 `LICENSE` and `runtime/source.tar.gz` with the exact corresponding sources, the patched
  files and the added worker included, plus the patch and its manifest. `build-commands.json` holds the compile, link,
  dependency and toolchain commands; the checkout's folder is `<MetaPool>` there and the home folder `~`, since the
  package travels in every release.

## Publication

`--build-id NAME` names the new package; by default the name holds the version, the variant and the GCC major, e.g.
`1.10.3-upstream-linux-gcc13`. An existing folder is never overwritten, even after an unfinished run: another build
needs a new ID. Publication uses Linux `renameat2(RENAME_NOREPLACE)`; a file system without it (a Windows mount in WSL
returned `EINVAL`) fails the build and keeps the package in the work folder — there is no fallback to an overwriting
rename. So builds and packages live on the Linux file system. On an error no package is published and no other
Kaiju is substituted.
