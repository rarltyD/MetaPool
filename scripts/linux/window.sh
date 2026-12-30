#!/bin/bash
# MetaPool's, MetaCleaner's or MetaGenus's window, by the name this file is started under. It needs a Python 3.10 or newer
# with Tk, from this computer's own system or conda (METAPOOL_WINDOW_PYTHON names one); the search does not.
HERE="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
APP="$(basename "$0")"
unset PYTHONPATH PYTHONHOME
PROBE='import sys
if sys.version_info < (3, 10): sys.exit(1)
import tkinter
from tkinter import font
try: root = tkinter.Tk()
except tkinter.TclError: sys.exit(4)
root.withdraw()
measure = font.nametofont("TkDefaultFont").measure
sys.exit(3 if measure(chr(0x416)) > 3 * measure("M") else 0)'     # a letter it lacks is drawn as \u0416
rough="" screen=yes
# the system's own first: conda's Tk usually has no smooth fonts, nor letters beyond English
for python in "${METAPOOL_WINDOW_PYTHON:-/usr/bin/python3}" python3 python3.14 python3.13 python3.12 python3.11 python3.10; do
  command -v "$python" > /dev/null || continue
  "$python" -I -B -c "$PROBE" 2> /dev/null
  case $? in
    0) exec "$python" -I -B "$HERE/scripts/$APP.pyw" ;;
    3) rough="${rough:-$python}" ;;
    4) screen=no ;;
  esac
done
if [ -n "$rough" ]; then
  echo "The Tk of $rough has no smooth fonts: letters look rough, and languages other than English may not show." >&2
  echo "Install your system's own Python with Tk (on Ubuntu: sudo apt install python3-tk) and open $APP again." >&2
  exec "$rough" -I -B "$HERE/scripts/$APP.pyw"
fi
if [ $screen = no ]; then
  echo "There is no screen to open the window on (DISPLAY=${DISPLAY:-not set}). Over SSH connect with ssh -X, or use" >&2
  echo "the command line: tools/metapool --help" >&2
  exit 2
fi
cat >&2 <<'END'
The window needs Python 3.10 or newer with Tk, which this Linux does not have yet. Install it with
  Debian, Ubuntu, Mint:  sudo apt install python3-tk
  Fedora, Alma, Rocky:   sudo dnf install python3-tkinter
  Arch, Manjaro:         sudo pacman -S python tk
  openSUSE:              sudo zypper install python3-tk
or name another Python: METAPOOL_WINDOW_PYTHON=/path/to/python3
The command line needs none of this: tools/metapool --help
END
exit 2
