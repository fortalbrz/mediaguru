@echo off
setlocal
cd /d "%~dp0"

:: Runs the two mediaguru background jobs without a console window, with the project's virtual environment:
::   run_scheduler  publishes the saved posts when their time comes
::   auto_response  answers the comments on our X posts
:: Only one copy of each may run: a copy that is already running (started by this script, a terminal,
:: "uv run" or the mediaguru.exe launcher) is stopped first. Stopping is a hard kill; both jobs are
:: crash-safe (a post is claimed before it is published, a reply is marked "sending" before it is posted).
:: Output goes to logs\<job>.log and logs\<job>.err.log (warnings and errors); the previous run's logs are
:: kept as *.prev.log.
::
:: Usage: run_back.cmd          start both (restart them if running)
::        run_back.cmd stop     stop both
::        run_back.cmd status   show what is running

set "ROOT=%~dp0"
set "PYW=%ROOT%.venv\Scripts\pythonw.exe"
set "LOGS=%ROOT%logs"
set "ACTION=%~1"
if "%ACTION%"=="" set "ACTION=start"

if /i "%ACTION%"=="status" goto status
if /i "%ACTION%"=="stop" goto stop
if /i not "%ACTION%"=="start" (
    echo usage: %~nx0 [start^|stop^|status]
    exit /b 2
)
if not exist "%PYW%" (
    echo %PYW% not found: run "uv sync" first
    exit /b 1
)
if not exist "%LOGS%" mkdir "%LOGS%"

call :kill run_scheduler || exit /b 1
call :kill auto_response || exit /b 1
call :launch run_scheduler || exit /b 1
call :launch auto_response || exit /b 1
exit /b 0

:stop
call :kill run_scheduler || exit /b 1
call :kill auto_response || exit /b 1
exit /b 0

:status
call :find run_scheduler
call :find auto_response
exit /b 0

:: ---------------------------------------------------------------------------------------------- helpers
:: A process is a copy of job %1 when it is python(w).exe or mediaguru.exe and its command line runs
:: "-m mediaguru <options> %1" or "mediaguru.exe <options> %1" (a pytest run with "-k %1" is not one).
:: The .venv pythonw.exe is a launcher that starts the real interpreter as a child: both are stopped,
:: and status shows only the outer process of each copy.

:kill
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$job = '%~1'; $re = '(-m +mediaguru|\\mediaguru(\.exe)?\x22?)( +-\S+( +[^-\s]\S*)?)* +' + $job + '( |$)';" ^
  "$found = @(Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and $_.Name -match '^(pythonw?|mediaguru)\.exe$' -and $_.CommandLine -match $re });" ^
  "if (-not $found) { Write-Output ('{0}: not running' -f $job); exit 0 }" ^
  "foreach ($p in $found) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue; Write-Output ('{0}: stopped pid {1}' -f $job, $p.ProcessId) }" ^
  "Wait-Process -Id $found.ProcessId -Timeout 15 -ErrorAction SilentlyContinue;" ^
  "if (Get-Process -Id $found.ProcessId -ErrorAction SilentlyContinue) { Write-Output ('{0}: still running after 15 s' -f $job); exit 1 }"
exit /b %errorlevel%

:find
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$job = '%~1'; $re = '(-m +mediaguru|\\mediaguru(\.exe)?\x22?)( +-\S+( +[^-\s]\S*)?)* +' + $job + '( |$)';" ^
  "$found = @(Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^(pythonw?|mediaguru)\.exe$' -and $_.CommandLine -match $re });" ^
  "if (-not $found) { Write-Output ('{0}: not running' -f $job) }" ^
  "$found = @($found | Where-Object { $found.ProcessId -notcontains $_.ParentProcessId });" ^
  "foreach ($p in $found) { Write-Output ('{0}: pid {1}, started {2:yyyy-MM-dd HH:mm}' -f $job, $p.ProcessId, $p.CreationDate) }"
exit /b 0

:launch
:: PYTHONUTF8 makes the redirected output UTF-8 (the console code page cannot encode every reply or emoji).
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$job = '%~1'; $log = Join-Path '%LOGS%' $job;" ^
  "foreach ($s in '.log', '.err.log') { if (Test-Path ($log + $s)) { Move-Item -Force ($log + $s) ($log + $s.Replace('.log', '.prev.log')) } }" ^
  "$env:PYTHONUTF8 = '1';" ^
  "$p = Start-Process -FilePath '%PYW%' -ArgumentList '-m', 'mediaguru', $job -WorkingDirectory '%ROOT%' -WindowStyle Hidden -RedirectStandardOutput ($log + '.log') -RedirectStandardError ($log + '.err.log') -PassThru; $null = $p.Handle;" ^
  "Start-Sleep -Seconds 3;" ^
  "if ($p.HasExited) { Write-Output ('{0}: exited at once (code {1}); see {2}.err.log' -f $job, $p.ExitCode, $log); exit 1 }" ^
  "Write-Output ('{0}: started pid {1}, logs in {2}.log' -f $job, $p.Id, $log)"
exit /b %errorlevel%
