@echo off
REM bcc_cutover.bat — move BCC from SQLite to PostgreSQL (runs bcc_cutover.ps1 elevated).
REM Stopping/starting services and pausing scheduled tasks need administrator rights.
REM Every step is logged to cutover.log in this folder.
net session >nul 2>&1
if errorlevel 1 (
    echo Requesting administrator elevation...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process powershell -Verb RunAs -ArgumentList '-NoProfile -ExecutionPolicy Bypass -File \"%~dp0bcc_cutover.ps1\"'"
    exit /b
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0bcc_cutover.ps1"
