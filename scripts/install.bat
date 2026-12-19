@echo off
rem agent-here-sdk one-shot installer - Windows (macOS/Linux: scripts/install.sh).
rem Same structure as agent-game-sdk install.bat: pick python -> .venv ->
rem pip install -e . (editable) -> python -m agent_here_sdk install
rem (skill install + automatic PATH registration).
rem Usage: scripts\install.bat [--target opencode,claude] [--choose-targets]
rem Without --target, first install asks which agent(s) get the skill
rem (numbered choices; remembered afterwards). PATH is registered
rem automatically; open a NEW terminal window to use agent-here.
rem NOTE: keep this file ASCII-only with CRLF line endings.
setlocal
for %%I in ("%~dp0..") do set "ROOT=%%~fI"
set "PY="
if defined PYTHON set "PY=%PYTHON%"
if not defined PY (
  where py >nul 2>nul && set "PY=py -3"
)
if not defined PY (
  where python >nul 2>nul && set "PY=python"
)
if not defined PY goto :nopython
%PY% -c "import sys; sys.exit(0 if sys.version_info>=(3,11) else 1)" >nul 2>nul
if errorlevel 1 goto :nopython
if not exist "%ROOT%\.venv\Scripts\python.exe" %PY% -m venv "%ROOT%\.venv"
"%ROOT%\.venv\Scripts\python.exe" -m pip install -U pip -q
if errorlevel 1 goto :fail
"%ROOT%\.venv\Scripts\python.exe" -m pip install -e "%ROOT%" -q
if errorlevel 1 goto :fail
echo --- SDK ready, running one-shot install ---
"%ROOT%\.venv\Scripts\python.exe" -m agent_here_sdk install %*
if errorlevel 1 goto :fail
echo.
echo Done. PATH was registered automatically during install.
echo Open a NEW PowerShell window, then run: agent-here update
exit /b 0
:nopython
echo Python 3.11+ is required but no interpreter was found.
echo   Install from https://www.python.org/downloads/ (tick "Add python to PATH")
echo   or set PYTHON=C:\path\to\python.exe and run this again.
exit /b 1
:fail
echo install FAILED at the step above. Fix the message and re-run this
echo script (it only fills what is missing).
exit /b 1
