#!/bin/bash
# MetaPool for Linux: installs into your home folder, or into the folder after --location.
# No administrator rights are needed; nothing outside that folder and this one is changed.
#   ./install.sh                              the first installation
#   ./install.sh --location /data/metapool    the same on a larger disk (databases take tens to hundreds of GB)
#   ./install.sh --update                     from an earlier MetaPool: its databases move to this one
#   ./install.sh --help                       everything else
cd "$(dirname "$(readlink -f "$0")")" || exit 1
if [ "$(uname -s)" != Linux ] || [ "$(uname -m)" != x86_64 ]; then
  echo "MetaPool needs Linux on a 64-bit Intel or AMD processor (x86_64); this is $(uname -s) on $(uname -m)." >&2
  exit 2
fi
if [ "$*" != --help ] && [ "$*" != -h ]; then
  echo "1/4 Checking the files of this folder…"
  if ! sha256sum --quiet --check SHA256SUMS; then
    echo "The MetaPool folder is incomplete or changed. Unpack the whole archive again into an empty folder." >&2
    exit 1
  fi
fi
exec env -u PYTHONPATH -u PYTHONHOME linux/python/launch-python -B scripts/install_linux.py "$@"
