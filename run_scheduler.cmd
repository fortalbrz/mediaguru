@echo off
cd /d "%~dp0"

:: Runs "mediaguru run_scheduler" without a console window, using the project's virtual environment.
:: Extra arguments are passed through (e.g. run_scheduler.cmd --once).
:: The empty "" is the window title that "start" requires when the program path is quoted.
start "run media guru scheduler" "%~dp0.venv\Scripts\pythonw.exe" -m mediaguru run_scheduler %*

exit /b 0
