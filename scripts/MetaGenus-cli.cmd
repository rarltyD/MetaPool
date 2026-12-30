@echo off
rem MetaGenus on the command line (docs\metagenus.md), for example:
rem   MetaGenus-cli.cmd references
rem   MetaGenus-cli.cmd run --samples C:\reads\samples.tsv --reference silva-144 --pair V3-V4 --out C:\results --name bees
rem It runs inside the MetaPool Linux system, with the runtime the window uses.
rem Another WSL system (Install-MetaPool.cmd --distribution NAME): set METAPOOL_DISTRIBUTION=NAME first.
if not defined METAPOOL_DISTRIBUTION set "METAPOOL_DISTRIBUTION=MetaPool-Ubuntu-24.04"
wsl -d %METAPOOL_DISTRIBUTION% -u metapool --exec bash -c "H=\"$(wslpath -a \"$0\")\"; [ -d \"$H/src\" ] || H=\"$H/..\"; R=$(ls -d ~/metapool-wsl-runtime-v*/worker-manifest.json 2>/dev/null | sort -V | tail -1 | xargs -r dirname); [ -n \"$R\" ] || { echo 'MetaPool Linux runtime not found: run Install-MetaPool.cmd first' >&2; exit 2; }; if [ -f \"$R/src/metapool/genus/cli.py\" ]; then S=\"$R/src\"; else S=\"$H/src\"; fi; exec env PYTHONPATH=\"$S\" \"$R/runtime/python/launch-python\" -B -m metapool.genus.cli \"$@\"" "%~dp0." %*
exit /b %ERRORLEVEL%
