@echo off
cd %~dp0
echo - cleaning
del /q /f "%~dp0dist\*.*"
if exist "%~dp0src\mediaguru.egg-info\" (
    rmdir /s /q "%~dp0src\mediaguru.egg-info"
)

echo - building
call %~dp0.venv/Scripts/activate
uv build
uv sync --all-extras
rmdir /s /q "%~dp0src\mediaguru.egg-info"

echo - update pyllmrouter
uv pip install --force-reinstall --no-deps pyllmrouter[all]

echo - install on venv
for %%f in ("%~dp0dist\mediaguru-*.whl") do uv pip install --force-reinstall --no-deps "%%f[all]"

echo - install on system
for %%f in ("%~dp0dist\mediaguru-*.whl") do uv pip install --system "%%f[all]"

for %%f in ("%~dp0dist\mediaguru-*.whl") do uv pip install --system --no-deps --force-reinstall "%%f[all]"

echo - config
set "MG_HOME=%MEDIAGURU_HOME%"
if not defined MG_HOME set "MG_HOME=%USERPROFILE%\.mediaguru"
if exist "%~dp0mediaguru.toml" (
    if not exist "%MG_HOME%\" mkdir "%MG_HOME%"
    copy /y "%~dp0mediaguru.toml" "%MG_HOME%\config.toml"
) else (
    echo   no mediaguru.toml here, nothing to copy
)

echo ------------------------------------
mediaguru --version
echo ------------------------------------