# What the archives carry that others made

MetaPool works offline, so its archives for Windows and for Linux bring along every program and library it uses. This page names each of
them, its license, and where the source of exactly that version is. The texts of the licenses are in the archives, at the places named here.

MetaPool itself (`src/`, `scripts/`, `native/`, `patches/`) is under the GNU GPL, version 3 or later ([LICENSE](../LICENSE)). Its source is in
the archives and in the repository, at the commit that the tag of the release names. `MetaPool.exe`, `MetaCleaner.exe` and `MetaGenus.exe` are
compiled from `native/launcher/`.

## The programs that search, clean and name

`metapool-linux-packages-v20.tar`, in the folder `linux/` of both archives. Every package in it is a folder with a list of its files, their
SHA-256 and the commands that built it.

| Program | License | Its source |
|---|---|---|
| Kaiju 1.10.3, unchanged: `engines/kaiju/1.10.3-upstream-linux-ubuntu24-v1`, `tools/kaiju/1.10.3-helpers-linux-ubuntu24-v1`, `tools/kaiju/1.10.3-dbtools-linux-ubuntu24-v1` | GPL-3.0-or-later; parts of NCBI BLAST+ (public domain), zstr (MIT) and ProducerConsumerQueue (Apache-2.0) are compiled in | `runtime/source.tar.gz` in each folder; [the project](https://github.com/bioinformatics-centre/kaiju/tree/v1.10.3) |
| Kaiju 1.10.3 with MetaPool's changes: `engines/kaiju/1.10.3-mem-lengths-v4-linux-ubuntu24-v3`, `engines/kaiju/1.10.3-greedy-frontier-v7-linux-ubuntu24-v3` | the same | the changed source in `runtime/source.tar.gz`, the changes alone in `runtime/patchset.patch` and in `patches/kaiju/` of this repository |
| MetaPool's own `mpmem-v7-linux-ubuntu24-v2`, `mpgreedy-v12-linux-ubuntu24-v2`, `mpfmi-v2-linux-ubuntu24-v2`, `mppack-v2-linux-ubuntu24-v2` in `tools/metapool/` | GPL-3.0-or-later | `source/` in each folder; `native/` in this repository |
| KronaTools 2.8.1: `tools/krona/2.8.1-metapool-v1` | its own, a BSD-style license (`LICENSE.txt`) | Perl and JavaScript: the files are the source; [the project](https://github.com/marbl/Krona/tree/v2.8.1) |
| Bowtie2 2.5.5: `tools/bowtie2/bowtie2-2.5.5-linux-ubuntu24-v1` | GPL-3.0 | `source/bowtie2-2.5.5.tar.gz` in the folder |
| VSEARCH 2.33.0: `tools/vsearch/vsearch-2.33.0-linux-ubuntu24-v1` | GPL-3.0 or BSD-2-Clause | `source/vsearch-2.33.0.tar.gz` in the folder |
| cutadapt 5.2 with dnaio 1.2.5 and xopen 2.1.0: `tools/cutadapt/cutadapt-5.2-cp312-linux-v1` | MIT | its authors' own packages from [PyPI](https://pypi.org/project/cutadapt/5.2/), unchanged; `tools.json` has the address and the SHA-256 of each |
| in the same folder isal 1.9.1, zlib-ng 1.1.0, backports.zstd 1.9.0 | PSF-2.0; compiled in: ISA-L (BSD-3-Clause), zlib-ng (zlib license), Zstandard (BSD-3-Clause) | [isal](https://pypi.org/project/isal/1.9.1/), [zlib-ng](https://pypi.org/project/zlib-ng/1.1.0/), [backports.zstd](https://pypi.org/project/backports.zstd/1.9.0/) on PyPI |

## The libraries beside those programs

They are Ubuntu 24.04's own files, unchanged, in `runtime/` of each package. The links lead to the source packages of exactly these versions.

| Library | Source package of Ubuntu | Beside |
|---|---|---|
| `libc.so.6`, `libm.so.6`, `ld-linux-x86-64.so.2` | glibc [2.39-0ubuntu8.14](https://launchpad.net/ubuntu/+source/glibc/2.39-0ubuntu8.14) | the two changed builds of Kaiju, `mpmem`, `mpgreedy`, `mpfmi`, `mppack` |
| | glibc [2.39-0ubuntu8.13](https://launchpad.net/ubuntu/+source/glibc/2.39-0ubuntu8.13) | VSEARCH |
| | glibc [2.39-0ubuntu8.12](https://launchpad.net/ubuntu/+source/glibc/2.39-0ubuntu8.12) | Bowtie2 |
| | glibc [2.39-0ubuntu8.9](https://launchpad.net/ubuntu/+source/glibc/2.39-0ubuntu8.9) | unchanged Kaiju |
| `libstdc++.so.6`, `libgcc_s.so.1` | gcc-14 [14.2.0-4ubuntu2~24.04.2](https://launchpad.net/ubuntu/+source/gcc-14/14.2.0-4ubuntu2~24.04.2) | the two changed builds of Kaiju, `mpmem`, `mpgreedy`, `mpfmi`, `mppack`, VSEARCH |
| | gcc-14 [14.2.0-4ubuntu2~24.04.1](https://launchpad.net/ubuntu/+source/gcc-14/14.2.0-4ubuntu2~24.04.1) | unchanged Kaiju, Bowtie2 |
| `libz.so.1` | zlib [1:1.3.dfsg-3.1ubuntu2.3](https://launchpad.net/ubuntu/+source/zlib/1:1.3.dfsg-3.1ubuntu2.3) | the two changed builds of Kaiju, `1.10.3-dbtools`, Bowtie2, VSEARCH |
| | zlib [1:1.3.dfsg-3.1ubuntu2.2](https://launchpad.net/ubuntu/+source/zlib/1:1.3.dfsg-3.1ubuntu2.2) | `1.10.3-upstream`, `1.10.3-helpers` |

glibc is under the LGPL-2.1-or-later; the libraries of GCC under the GPL-3.0-or-later with the GCC Runtime Library Exception; zlib under the zlib
license.

## Only in the archive for Windows

- **The Ubuntu system for WSL**, `linux/ubuntu-24.04.5-wsl-amd64.wsl`: Canonical's official image, unchanged, from
  [releases.ubuntu.com](https://releases.ubuntu.com/24.04.5/) (SHA-256 `bb415d824822c4b878125729af451a5d18fb13d1cf5cbed9a7393ad64ac6039e`).
  Canonical's [policy](https://canonical.com/legal/intellectual-property-policy) allows passing it on unmodified. Its packages and their versions
  are listed in the `.manifest` file beside it there and in `/var/lib/dpkg/status` inside it, their licenses in `/usr/share/doc/<package>/copyright`; the
  source of each is at `https://launchpad.net/ubuntu/+source/<source package>/<version>`, or by `apt-get source` in the installed system. MetaPool's
  Python inside that system is a copy of the system's own.
- **Python for Windows**, `runtime/python`: the official build of CPython 3.12.10 for x64, unchanged, from
  [python.org](https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.zip) (SHA-256
  `8649692de846c56a7189d6dae5c322ab20deb1b5908b6f39426b62a36f39415d`), without its documentation, pip, IDLE and what only programmers need. With it come
  OpenSSL 3.0.16, SQLite 3.49.1, Tcl/Tk 8.6.15, zlib 1.3.1, Expat 2.7.1, libffi 3.4.4, bzip2 1.0.8, XZ Utils 5.2.5 and mpdecimal 2.5.1, signed as Python itself
  by the Python Software Foundation, and Microsoft's Visual C++ runtime 14.42 (`vcruntime140.dll`, `vcruntime140_1.dll`). All of it is under permissive
  licenses, whose texts are in `licenses/`: `Python-LICENSE.txt`, `Python-incorporated-software.html` (a page of Python's own documentation) and
  `Tcl-Tk-license.terms`; SQLite and XZ Utils' library are in the public domain. Sources: [Python 3.12.10](https://www.python.org/ftp/python/3.12.10/) and
  [the libraries it is built with](https://github.com/python/cpython-source-deps).

## Only in the archive for Linux

**Python**, `linux/python`: Ubuntu's CPython 3.12.3 and the libraries it loads, unchanged. `bundle-manifest.json` there lists every file with its SHA-256 and every
package with its version, `licenses/` has the notice of each.

| Source package of Ubuntu | License |
|---|---|
| python3.12 [3.12.3-1ubuntu0.19](https://launchpad.net/ubuntu/+source/python3.12/3.12.3-1ubuntu0.19), python3-stdlib-extensions [3.12.3-0ubuntu1](https://launchpad.net/ubuntu/+source/python3-stdlib-extensions/3.12.3-0ubuntu1) | PSF-2.0 |
| glibc [2.39-0ubuntu8.14](https://launchpad.net/ubuntu/+source/glibc/2.39-0ubuntu8.14) | LGPL-2.1-or-later |
| gcc-14 [14.2.0-4ubuntu2~24.04.2](https://launchpad.net/ubuntu/+source/gcc-14/14.2.0-4ubuntu2~24.04.2) | GPL-3.0-or-later with the GCC Runtime Library Exception |
| readline [8.2-4build1](https://launchpad.net/ubuntu/+source/readline/8.2-4build1), gdbm [1.23-5.1build1](https://launchpad.net/ubuntu/+source/gdbm/1.23-5.1build1) | GPL-3.0-or-later |
| db5.3 [5.3.28+dfsg2-7](https://launchpad.net/ubuntu/+source/db5.3/5.3.28+dfsg2-7) | the Sleepycat license |
| libxcrypt [1:4.4.36-4build1](https://launchpad.net/ubuntu/+source/libxcrypt/1:4.4.36-4build1) | LGPL-2.1-or-later |
| openssl [3.0.13-0ubuntu3.18](https://launchpad.net/ubuntu/+source/openssl/3.0.13-0ubuntu3.18) | Apache-2.0 |
| ncurses [6.4+20240113-1ubuntu2.2](https://launchpad.net/ubuntu/+source/ncurses/6.4+20240113-1ubuntu2.2), expat [2.6.1-2ubuntu0.10](https://launchpad.net/ubuntu/+source/expat/2.6.1-2ubuntu0.10), libffi [3.4.6-1build1](https://launchpad.net/ubuntu/+source/libffi/3.4.6-1build1) | MIT and MIT-style |
| bzip2 [1.0.8-5.1ubuntu0.1](https://launchpad.net/ubuntu/+source/bzip2/1.0.8-5.1ubuntu0.1), zlib [1:1.3.dfsg-3.1ubuntu2.3](https://launchpad.net/ubuntu/+source/zlib/1:1.3.dfsg-3.1ubuntu2.3) | their own permissive licenses |
| sqlite3 [3.45.1-1ubuntu2.12](https://launchpad.net/ubuntu/+source/sqlite3/3.45.1-1ubuntu2.12), xz-utils [5.6.1+really5.4.5-1ubuntu0.4](https://launchpad.net/ubuntu/+source/xz-utils/5.6.1+really5.4.5-1ubuntu0.4) | public domain |

The window uses the Python with Tk of the computer it runs on; it is not in the archive.
