@echo off
setlocal
title ALIAS
cd /d "%~dp0"
rem Usage: ALIAS.bat            (asks Browser/Window, Enter = last choice)
rem        ALIAS.bat browser    or    ALIAS.bat window
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\bootstrap.ps1" -Mode "%~1"
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
  echo.
  echo ALIAS stopped with exit code %RC%. Details are in the "logs" folder.
  pause
)
endlocal & exit /b %RC%
