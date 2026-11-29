@echo off
setlocal
chcp 65001 >nul 2>&1
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
set "HERE=%~dp0"
set "PYEXE=%HERE%python\python.exe"
set "PYARGS="
if exist "%PYEXE%" goto run
set "PYEXE=py.exe"
set "PYARGS=-3"
"%PYEXE%" %PYARGS% -c "import tkinter" >nul 2>&1
if errorlevel 1 (
  set "PYEXE=python.exe"
  set "PYARGS="
)
"%PYEXE%" %PYARGS% -c "import tkinter" >nul 2>&1
if errorlevel 1 (
  echo [ERROR] Python with Tkinter is required. Use the portable package or install Python with Tcl/Tk.
  pause
  exit /b 1
)
:run
"%PYEXE%" %PYARGS% "%HERE%gui.py"
if errorlevel 1 pause
