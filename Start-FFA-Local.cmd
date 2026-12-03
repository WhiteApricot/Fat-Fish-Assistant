@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Start-FFA-Local.ps1" %*
set "FFA_LOCAL_EXIT=%ERRORLEVEL%"
pause
exit /b %FFA_LOCAL_EXIT%
