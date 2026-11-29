@echo off
setlocal
chcp 65001 >nul 2>&1
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

rem ============================================================
rem  Unity container packer launcher  (ASCII only on purpose)
rem
rem  DATA IS PRICELESS. PACKING CARRIES RISK. BACK UP FIRST.
rem
rem  Usage (all messages are printed by pack.py in Chinese):
rem    Pack.bat            interactive menu
rem    Pack.bat 1..5       pick a mode directly
rem    Pack.bat --lzma --crunch --yes     raw options
rem ============================================================

set "HERE=%~dp0"
set "PKG=%HERE%pack.py"

if not exist "%PKG%" (
  echo [ERROR] pack.py missing next to this launcher.
  pause
  exit /b 1
)

rem Prefer the bundled portable runtime shipped in the release package.
set "PYEXE="
set "PYARGS="
rem PYEXE is quoted where it is used, so a path with spaces/&/() is fine.
rem PYARGS is appended verbatim, so it must stay space-free (e.g. -3).
if exist "%HERE%python\python.exe" call :probe "%HERE%python\python.exe" ""

rem Otherwise pick the first interpreter that really has the required modules.
if not defined PYEXE call :probe "E:\application\anaconda\python.exe" ""
if not defined PYEXE call :probe "py.exe" "-3"
if not defined PYEXE call :probe "python.exe" ""
if not defined PYEXE call :probe "python3.exe" ""

if not defined PYEXE (
  echo [ERROR] No usable Python 3 found.
  echo         Need Python 3.9+ with: UnityPy lz4 numpy Pillow
  echo         If you have one, edit this file and set PYEXE to its full path.
  pause
  exit /b 1
)

"%PYEXE%" %PYARGS% "%PKG%" %*
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" (
  echo [exit code %RC%]  See messages above.
)
pause
exit /b %RC%

:probe
"%~1" %~2 -c "import UnityPy, lz4, numpy, PIL" >nul 2>&1
if errorlevel 1 exit /b 0
set "PYEXE=%~1"
set "PYARGS=%~2"
exit /b 0