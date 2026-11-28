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
set "PY="
if exist "%HERE%python\python.exe" set "PY=%HERE%python\python.exe"

rem Otherwise pick the first interpreter that really has the required modules.
if not defined PY call :probe "E:\application\anaconda\python.exe"
if not defined PY call :probe "py -3"
if not defined PY call :probe "python"
if not defined PY call :probe "python3"

if not defined PY (
  echo [ERROR] No usable Python 3 found.
  echo         Need Python 3.9+ with: UnityPy lz4 numpy Pillow
  echo         If you have one, edit this file and set PY to its full path.
  pause
  exit /b 1
)

%PY% "%PKG%" %*
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" (
  echo [exit code %RC%]  See messages above.
)
pause
exit /b %RC%

:probe
%~1 -c "import UnityPy, lz4, numpy, PIL" >nul 2>&1
if %ERRORLEVEL%==0 set "PY=%~1"
exit /b 0