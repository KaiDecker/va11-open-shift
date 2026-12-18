@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
set "APP=%~dp0runtime\open-shift.pyz"
if not exist "%APP%" (
  echo Please extract the entire OPEN SHIFT ZIP before starting.
  pause
  exit /b 1
)
if exist "%~dp0runtime\python.exe" (
  "%~dp0runtime\python.exe" -I -B "%APP%" %*
  goto :done
)
py -3 -I -c "import sys;sys.exit(sys.version_info < (3,11))" >nul 2>&1
if not errorlevel 1 (
  py -3 -I -B "%APP%" %*
  goto :done
)
python -I -c "import sys;sys.exit(sys.version_info < (3,11))" >nul 2>&1
if not errorlevel 1 (
  python -I -B "%APP%" %*
  goto :done
)
echo This package needs Python 3.11+. Use the offline ZIP to play without installing Python.
pause
exit /b 1
:done
if errorlevel 1 (
  echo OPEN SHIFT could not start. See the message above.
  pause
  exit /b 1
)
exit /b 0
