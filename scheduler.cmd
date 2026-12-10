@echo off
cd %~dp0
call %~dp0.venv/Scripts/activate
python -m mediaguru scheduler 7
