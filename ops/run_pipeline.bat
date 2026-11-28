@echo off
rem Scheduled entry point (Task Scheduler). Paths are relative to this file, so the repository can live anywhere.
cd /d "%~dp0.."
rem UTF-8 for this run and every step it starts, so output written to the log file never fails on a character
set PYTHONUTF8=1
if not exist logs mkdir logs
".venv\Scripts\python.exe" src\run_pipeline.py >> logs\pipeline.log 2>&1
exit /b %ERRORLEVEL%
