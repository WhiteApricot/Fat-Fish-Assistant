@echo off
setlocal
chcp 65001 >nul
powershell.exe -NoProfile -STA -ExecutionPolicy Bypass -File "%~dp0..\scripts\desktop\Invoke-Desktop.ps1" -Action Start -ReturnAfterLaunch %*
set "FFA_RESULT=%ERRORLEVEL%"
if not "%FFA_RESULT%"=="0" pause
exit /b %FFA_RESULT%
