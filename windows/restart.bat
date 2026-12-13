@echo off
setlocal DisableDelayedExpansion
REM dChatroom - restarts the server and waits until it is listening.
set "PAUSE_ON_FAILURE=1"
if /i "%~1"=="--no-pause" (
    set "PAUSE_ON_FAILURE="
    shift /1
)
if /i "%~1"=="--rules-file" goto restart_with_rules
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0server_ctl.ps1" restart
set "RESULT=%ERRORLEVEL%"
goto restart_result

:restart_with_rules
if /i "%~3"=="--no-pause" set "PAUSE_ON_FAILURE="
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0server_ctl.ps1" restart -RulesFile "%~2"
set "RESULT=%ERRORLEVEL%"

:restart_result
if not "%RESULT%"=="0" (
    echo.
    echo Server control failed with exit code %RESULT%. See details above.
    if defined PAUSE_ON_FAILURE call "%~dp0pause_if_interactive.bat"
)
exit /b %RESULT%
