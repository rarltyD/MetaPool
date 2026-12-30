@echo off
setlocal EnableExtensions DisableDelayedExpansion
rem ASCII-only batch with CRLF: cmd.exe must not reinterpret its own code page.
if not exist "%~dp0MetaPool.pyw" goto missing_launcher
set "METAPOOL_EXECUTABLE="
if defined METAPOOL_PYTHON if exist "%METAPOOL_PYTHON%" set "METAPOOL_EXECUTABLE=%METAPOOL_PYTHON%"
if defined METAPOOL_EXECUTABLE goto launch
rem The Python of a release folder built into dist\ serves the sources too.
for /d %%I in ("%~dp0dist\MetaPool-*") do if exist "%%~I\runtime\python\pythonw.exe" set "METAPOOL_EXECUTABLE=%%~I\runtime\python\pythonw.exe"
if defined METAPOOL_EXECUTABLE goto launch
for %%I in (pythonw.exe) do set "METAPOOL_EXECUTABLE=%%~$PATH:I"
if defined METAPOOL_EXECUTABLE goto launch
echo MetaPool needs Python 3.10+ with Tkinter.
echo Install Python or set METAPOOL_PYTHON to its pythonw.exe path.
pause
exit /b 1
:launch
"%COMSPEC%" /d /c exit 0
start "" "%METAPOOL_EXECUTABLE%" "%~dp0MetaPool.pyw"
if errorlevel 1 goto launch_failed
exit /b 0
:missing_launcher
echo MetaPool.pyw is missing next to MetaPool.cmd.
pause
exit /b 1
:launch_failed
echo Windows could not start the selected Python executable.
echo Check METAPOOL_PYTHON and the Python installation.
pause
exit /b 1
