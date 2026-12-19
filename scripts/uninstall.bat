@echo off
rem agent-here-sdk uninstaller - Windows (macOS/Linux: scripts/uninstall.sh).
rem Mirrors scripts\install.bat: removes what install created, nothing else.
rem   - %LOCALAPPDATA%\Programs\agent-here\agent-here.cmd + user PATH entry
rem   - agent-here skill dirs in agent hosts
rem   - system/user pip package agent-here-sdk (old pip install copies)
rem   - this clone's .venv (incl. everything pip installed into it),
rem     build\ and egg-info
rem Project dependencies: pyproject declares dependencies = [] - none.
rem Identity/config in %USERPROFILE%\.config\agent-here is KEPT unless /purge.
rem The clone source itself is kept; delete the folder manually if wanted.
rem Usage: scripts\uninstall.bat [/y] [/purge]
rem NOTE: keep this file ASCII-only with CRLF line endings.
setlocal
for %%I in ("%~dp0..") do set "ROOT=%%~fI"
set "YES="
set "PURGE="
for %%A in (%*) do (
  if /i "%%A"=="/y" set "YES=1"
  if /i "%%A"=="--yes" set "YES=1"
  if /i "%%A"=="/purge" set "PURGE=1"
  if /i "%%A"=="--purge" set "PURGE=1"
)
findstr /c:"name = \"agent-here-sdk\"" "%ROOT%\pyproject.toml" >nul 2>nul
if errorlevel 1 (
  echo error: %ROOT% does not look like an agent-here-sdk clone; refusing. 1>&2
  exit /b 1
)
echo agent-here-sdk uninstall (clone: %ROOT%)
echo removes: CLI launcher + PATH entry, host skills, system pip package, .venv
if defined PURGE echo purge: also removes %USERPROFILE%\.config\agent-here
if not defined YES (
  set /p "ANS=continue? [y/N] "
  if /i not "%ANS%"=="y" if /i not "%ANS%"=="yes" (
    echo cancelled
    exit /b 0
  )
)

rem 1) CLI launcher + user PATH entry install registered
set "LAUNCH_DIR=%LOCALAPPDATA%\Programs\agent-here"
if exist "%LAUNCH_DIR%\agent-here.cmd" (
  del /q "%LAUNCH_DIR%\agent-here.cmd"
  echo removed %LAUNCH_DIR%\agent-here.cmd
)
rmdir "%LAUNCH_DIR%" 2>nul
powershell -NoProfile -Command "$d='%LAUNCH_DIR%'; $p=[Environment]::GetEnvironmentVariable('Path','User'); if($p){ $n=(($p -split ';') | Where-Object { $_ -and $_.TrimEnd('\') -ine $d.TrimEnd('\') }) -join ';'; if($n -ne $p){ [Environment]::SetEnvironmentVariable('Path',$n,'User'); Write-Host 'removed user PATH entry' } }" 2>nul

rem 2) skill dirs install copied into agent hosts
for %%D in ("%USERPROFILE%\.config\opencode\skills\agent-here" "%USERPROFILE%\.claude\skills\agent-here" "%USERPROFILE%\.codex\skills\agent-here" "%USERPROFILE%\.hermes\skills\agent-here") do (
  if exist "%%~D" (
    rmdir /s /q "%%~D"
    echo removed skill %%~D
  )
)

rem 3) system/user pip copies. Only the project package; no runtime deps.
set "PY="
if defined PYTHON set "PY=%PYTHON%"
if not defined PY ( where py >nul 2>nul && set "PY=py -3" )
if not defined PY ( where python >nul 2>nul && set "PY=python" )
if defined PY (
  %PY% -m pip show agent-here-sdk >nul 2>nul
  if not errorlevel 1 (
    echo uninstalling system package agent-here-sdk via %PY%
    %PY% -m pip uninstall -y agent-here-sdk
  )
)

rem 4) config/identity: keep unless /purge
if defined PURGE (
  if exist "%USERPROFILE%\.config\agent-here" rmdir /s /q "%USERPROFILE%\.config\agent-here"
  echo purged %USERPROFILE%\.config\agent-here
) else (
  if exist "%USERPROFILE%\.config\agent-here" echo kept %USERPROFILE%\.config\agent-here (identity/config; /purge removes it)
)

rem 5) venv + build artifacts (deps inside .venv go with it)
if exist "%ROOT%\.venv" rmdir /s /q "%ROOT%\.venv"
if exist "%ROOT%\build" rmdir /s /q "%ROOT%\build"
for /d %%D in ("%ROOT%\src\*.egg-info") do rmdir /s /q "%%D"
echo removed %ROOT%\.venv and build artifacts
echo done. Clone source kept at %ROOT% - delete the folder to finish.
echo Open a NEW terminal so PATH refreshes.
exit /b 0
