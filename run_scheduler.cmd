@echo off
cd /d "%~dp0"

:: Se usar ambiente virtual (venv / uv), aponte direto para o pythonw.exe dele:
:: call %~dp0.venv/Scripts/activate
:: start "" "%~dp0.venv\Scripts\pythonw.exe" -m mediaguru run_scheduler %1 %2

:: Caso use o Python global do sistema, substitua a linha acima por:
start "%PYTHON_PATH%/python.exew" -m mediaguru run_scheduler %1 %2

exit /b 0
