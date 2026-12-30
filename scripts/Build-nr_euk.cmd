@echo off
rem MetaPool: build (or continue building) a fresh nr_euk from NCBI nr (docs\nr_euk_build.md).
rem After any shutdown run it again: it continues where it stopped.
rem Extra options go after the name, e.g.  Build-nr_euk.cmd --parts 8  (kept for later runs)
rem Another WSL system (Install-MetaPool.cmd --distribution NAME): set METAPOOL_DISTRIBUTION=NAME first.
if not defined METAPOOL_DISTRIBUTION set "METAPOOL_DISTRIBUTION=MetaPool-Ubuntu-24.04"
wsl -d %METAPOOL_DISTRIBUTION% -u metapool --exec bash -lc "H=\"$(wslpath -a \"$0\")\"; [ -f \"$H/scripts/build_nr_euk.py\" ] || H=\"$H/..\"; cd \"$H\" || exit 2; R=$(ls -d ~/metapool-wsl-runtime-v*/worker-manifest.json 2>/dev/null | sort -V | tail -1 | xargs -r dirname); [ -n \"$R\" ] || { echo 'MetaPool Linux runtime not found: run Install-MetaPool.cmd first' >&2; exit 2; }; \"$R/runtime/python/launch-python\" -B scripts/build_nr_euk.py \"$@\" 2>&1 | tee -a ~/nr_euk_build.log" "%~dp0." %*
echo.
echo Log: ~/nr_euk_build.log inside MetaPool Linux. Close this window when you have read it.
pause
