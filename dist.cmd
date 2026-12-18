@echo off
cd %~dp0
set "TORCH_INDEX=https://download.pytorch.org/whl/cu132"
echo - cleaning
del /q /f "%~dp0dist\*.*" 2>nul
if exist "%~dp0src\mediaguru.egg-info\" (
    rmdir /s /q "%~dp0src\mediaguru.egg-info"
)

echo - building
call %~dp0.venv/Scripts/activate
uv build
uv sync --all-extras
uv pip install --reinstall-package torch --extra-index-url "%TORCH_INDEX%" --index-strategy unsafe-best-match torch
rmdir /s /q "%~dp0src\mediaguru.egg-info"

echo - update pyllmrouter
uv pip install --force-reinstall --no-deps pyllmrouter[all]

echo - install on venv
for %%f in ("%~dp0dist\mediaguru-*.whl") do uv pip install --force-reinstall --no-deps "%%f[all]"

echo - install on system
for %%f in ("%~dp0dist\mediaguru-*.whl") do uv pip install --system --extra-index-url "%TORCH_INDEX%" --index-strategy unsafe-best-match "%%f[all]"
REM for %%f in ("%~dp0dist\mediaguru-*.whl") do uv pip install --system --no-deps --force-reinstall "%%f[all]"

echo - config
set "MG_HOME=%MEDIAGURU_HOME%"
if not defined MG_HOME set "MG_HOME=%USERPROFILE%\.mediaguru"
if exist "%~dp0config.toml" (
    if not exist "%MG_HOME%\" mkdir "%MG_HOME%"
    copy /y "%~dp0config.toml" "%MG_HOME%\config.toml"
) else (
    echo   no config.toml here, nothing to copy
)

call %~dp0.venv/Scripts/deactivate

echo ------------------------------------
mediaguru --version
echo ------------------------------------