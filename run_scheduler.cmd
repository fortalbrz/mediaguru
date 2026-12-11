@echo off
cd %~dp0
REM call %~dp0.venv/Scripts/activate
"%PYTHON_PATH%/python.exe" -m mediaguru run_scheduler
