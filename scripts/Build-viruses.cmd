@echo off
rem MetaPool: build the viruses database (NCBI RefSeq viral genomes; docs\viruses_build.md).
rem After any shutdown run it again: it continues where it stopped.
rem Works on a laptop: the database is small (about 1 GB).
rem Another WSL system (Install-MetaPool.cmd --distribution NAME): set METAPOOL_DISTRIBUTION=NAME first.
if not defined METAPOOL_DISTRIBUTION set "METAPOOL_DISTRIBUTION=MetaPool-Ubuntu-24.04"
wsl -d %METAPOOL_DISTRIBUTION% -u metapool --exec bash -lc "H=\"$(wslpath -a \"$0\")\"; [ -f \"$H/scripts/build_viruses.py\" ] || H=\"$H/..\"; cd \"$H\" || exit 2; R=$(ls -d ~/metapool-wsl-runtime-v*/worker-manifest.json 2>/dev/null | sort -V | tail -1 | xargs -r dirname); [ -n \"$R\" ] || { echo 'MetaPool Linux runtime not found: run Install-MetaPool.cmd first' >&2; exit 2; }; \"$R/runtime/python/launch-python\" -B scripts/build_viruses.py \"$@\" 2>&1 | tee -a ~/viruses_build.log" "%~dp0." %*
echo.
echo Log: ~/viruses_build.log inside MetaPool Linux. Close this window when you have read it.
pause
