# Read by the commands of the Linux release: the folder, the installed runtime and MetaPool's home.
HERE="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../.." && pwd)"
if [ ! -f "$HERE/wsl-worker.json" ]; then
  echo "MetaPool is not installed yet: run $HERE/install.sh first." >&2
  exit 2
fi
RUNTIME="$("$HERE/linux/python/launch-python" -c 'import json, os, sys
with open(sys.argv[1], encoding="utf-8") as stream:
    sys.stdout.buffer.write(os.fsencode(json.load(stream)["linux_root"]))' "$HERE/wsl-worker.json")"
if [ ! -x "$RUNTIME/runtime/python/launch-python" ]; then
  echo "The installed MetaPool was not found: ${RUNTIME:-?}. Is its disk mounted? Else run $HERE/install.sh --help." >&2
  exit 2
fi
export METAPOOL_RUNTIME="$RUNTIME"
# MetaPool's home: the packages, the runtimes and the builders' temporary files are looked for there
export HOME="${RUNTIME%/*}"
export PYTHONPATH="$RUNTIME/src" PYTHONUTF8=1
PYTHON="$RUNTIME/runtime/python/launch-python"
