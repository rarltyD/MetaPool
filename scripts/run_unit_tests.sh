#!/bin/bash
# Windows unit tests (Git Bash on Windows): the bundled Python of this PC when it is there, else PYTHON or `python`.
# Their windows open on a desktop of their own and are not seen (tests/out_of_sight.py; SEEN=1: on the screen).
# usage: scripts/run_unit_tests.sh ['test_greedy*.py'] [lines of output to show]
# The exit status is Python's (a failed run is not hidden by the filter of the output).
cd "$(dirname "$0")/.." || exit 1
BUNDLED=$(ls -d dist/MetaPool-*/runtime/python/python.exe 2>/dev/null | head -n 1)
if [ -n "${PYTHON:-}" ]; then
    PY="$PYTHON"
elif [ -n "$BUNDLED" ]; then
    PY="$BUNDLED"
else
    PY=python
fi
OUT_OF_SIGHT=("$PY" -B tests/out_of_sight.py)
[ -n "${SEEN:-}" ] && OUT_OF_SIGHT=()
"${OUT_OF_SIGHT[@]}" "$PY" -B -c "import sys, os; sys.path.insert(0, os.path.abspath('src')); import unittest; unittest.main(module=None, argv=['u','discover','-s','tests/unit','-p','${1:-test*.py}'])" 2>&1 | grep -v '^\.*$' | tail -${2:-40}
exit "${PIPESTATUS[0]}"
