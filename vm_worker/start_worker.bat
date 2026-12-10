@echo off
chcp 65001 >nul
echo [Remote CUA] Starting VM Worker Daemon on port 18765...
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0worker.ps1" -Port 18765 -Token "CHANGE_ME_LOCAL_TOKEN"
pause
