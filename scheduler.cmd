:: Se usar ambiente virtual (venv / uv), aponte direto para o pythonw.exe dele:
:: call %~dp0.venv/Scripts/activate
:: start "" "%~dp0.venv\Scripts\pythonw.exe" -m mediaguru scheduler 7 --yes

:: Caso use o Python global do sistema, substitua a linha acima por:
start "%PYTHON_PATH%/python.exew" -m mediaguru scheduler 7 --yes

exit /b 0