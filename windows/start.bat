@echo off
setlocal
REM dChatroom - interactive startup opens the verified local room.
REM Use --no-pause for a quiet launch. Use stop.bat / restart.bat for server control.
cd /d "%~dp0.."
if not exist ".venv\Scripts\python.exe" (
    call "%~dp0ensure_venv.bat"
    if errorlevel 1 exit /b 1
)
set "OPEN_TAB=-InteractiveIfConsole"
if /i "%~1"=="--no-pause" set "OPEN_TAB="
if "%DCHATROOM_NO_PAUSE%"=="1" set "OPEN_TAB="
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0server_ctl.ps1" start %OPEN_TAB%
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" (
    echo.
    echo Server control failed with exit code %RESULT%. See details above.
    if /i not "%~1"=="--no-pause" call "%~dp0pause_if_interactive.bat"
)
exit /b %RESULT%
