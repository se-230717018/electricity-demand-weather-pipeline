@echo off
rem Scheduled check from outside the pipeline (Task Scheduler), a few minutes after each pipeline run.
cd /d "%~dp0.."
set PYTHONUTF8=1
if not exist logs mkdir logs
".venv\Scripts\python.exe" src\monitor.py >> logs\monitor.log 2>&1
exit /b %ERRORLEVEL%
