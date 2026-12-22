@echo off
setlocal
cd /d "%~dp0"
if "%~1"=="" goto usage
if not exist ".venv\Scripts\python.exe" goto missing
".venv\Scripts\python.exe" -m app.cli import-notices "%~f1" --check
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m app.cli import-notices "%~f1"
if errorlevel 1 goto failed
echo Import complete. Check /api/tenders/all for eligible records.
pause
exit /b 0
:usage
echo Drag a completed copy of docs\tender_notices_template.csv onto this file.
goto failed
:missing
echo The tenderai virtual environment is missing.
:failed
pause
exit /b 1
