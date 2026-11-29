@echo off
chcp 65001 >nul
setlocal
title OpenCodeBypass by Unkn0Wms1337
cd /d "%~dp0src"
where python >nul 2>nul
if errorlevel 1 (
    echo Python not found. Install Python 3 from https://python.org/
    pause
    exit /b 1
)
python console_app.py %*
exit /b %ERRORLEVEL%
