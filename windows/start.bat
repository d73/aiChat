@echo off
setlocal
REM aiChat - interactive startup opens the verified local room.
REM Use --no-pause for a quiet launch. Use stop.bat / restart.bat for server control.
cd /d "%~dp0.."
if not exist ".venv\Scripts\python.exe" (
    call "%~dp0ensure_venv.bat"
    if errorlevel 1 exit /b 1
)
if /i "%~1"=="--no-pause" goto quiet
if "%AICHAT_NO_PAUSE%"=="1" goto quiet
if not defined AICHAT_NO_PAUSE if "%DCHATROOM_NO_PAUSE%"=="1" goto quiet
".venv\Scripts\python.exe" -m aichat.server.windows_start
set "RESULT=%ERRORLEVEL%"
goto report

:quiet
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0server_ctl.ps1" start
set "RESULT=%ERRORLEVEL%"

:report
if not "%RESULT%"=="0" (
    echo.
    echo Server control failed with exit code %RESULT%. See details above.
    if /i not "%~1"=="--no-pause" call "%~dp0pause_if_interactive.bat"
)
exit /b %RESULT%
