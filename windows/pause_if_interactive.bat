@echo off
REM Redirection means this is not an interactive console; callers may also opt out.
if "%AICHAT_NO_PAUSE%"=="1" exit /b 0
if not defined AICHAT_NO_PAUSE if "%DCHATROOM_NO_PAUSE%"=="1" exit /b 0
powershell -NoProfile -Command "if ([Console]::IsInputRedirected) { exit 1 } else { exit 0 }"
if not errorlevel 1 pause
exit /b 0
