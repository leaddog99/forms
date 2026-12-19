@echo off
REM ====================================================================
REM bailey_lockdown.bat — close BAILEY services nothing uses (2026-12-19).
REM
REM Audit 12-19: no machine maps BAILEY's shares (MARLEY maps only ADAM;
REM backups push TO ADAM), IIS :80 serves only the default page, the PEM web
REM console :8080 was last used from another machine Jan 2026, and SQL
REM Server Express (2023 db leaddogJR) had no user connection since 12-13.
REM
REM   1. remove file shares CDRIVE (C:\, Everyone Full) and Users (Everyone Full)
REM   2. stop + disable IIS (W3SVC), PEM web console (PEMHTTPD-x64),
REM      SQL Server Express (MSSQL$SQLEXPRESS) and its telemetry service
REM
REM Nothing is deleted: the folders and the SQL database stay on disk.
REM UNDO a share:   New-SmbShare -Name CDRIVE -Path C:\ -FullAccess Everyone
REM UNDO a service: Set-Service <name> -StartupType Automatic; Start-Service <name>
REM Result is written to bailey_lockdown.log next to this file.
REM Self-elevates via UAC.
REM ====================================================================
net session >nul 2>&1
if errorlevel 1 (
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b
)
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$log='%~dp0bailey_lockdown.log'; Start-Transcript $log -Force | Out-Null;" ^
  "foreach($s in 'CDRIVE','Users'){ if(Get-SmbShare $s -ea 0){ Remove-SmbShare $s -Force; 'removed share ' + $s } else { 'share ' + $s + ' already gone' } };" ^
  "foreach($n in 'W3SVC','PEMHTTPD-x64','MSSQL$SQLEXPRESS','SQLTELEMETRY$SQLEXPRESS'){ Stop-Service $n -Force -ea 0; Set-Service $n -StartupType Disabled; $x=Get-Service $n; $n + ': ' + $x.Status + ' / ' + $x.StartType };" ^
  "Get-SmbShare | ft Name,Path -auto | Out-String; Stop-Transcript | Out-Null"
echo.
echo Done. Result saved to %~dp0bailey_lockdown.log
pause
