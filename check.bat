@echo off
rem unireq acceptance script: ruff lint + ruff format check + compileall + unittest
rem Usage: check.bat (Windows cmd / PowerShell); set PYTHON=python3 to override interpreter
setlocal
cd /d "%~dp0"

if not defined PYTHON set "PYTHON=python"

echo [1/4] ruff check
"%PYTHON%" -m ruff check .
if errorlevel 1 exit /b 1

echo [2/4] ruff format --check
"%PYTHON%" -m ruff format --check .
if errorlevel 1 exit /b 1

echo [3/4] compileall
"%PYTHON%" -m compileall -q unireq tests
if errorlevel 1 exit /b 1

echo [4/4] unittest
"%PYTHON%" -m unittest discover -s tests -t .
if errorlevel 1 exit /b 1

echo OK: all checks passed
exit /b 0
