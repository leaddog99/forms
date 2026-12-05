@echo off
REM ====================================================================
REM bcc_backup_scheduled.bat — NON-interactive daily backup for the
REM Windows Task Scheduler. Same job as bcc_backup.bat but:
REM   - no `pause` (a scheduled run has no console to read a keypress;
REM     pause would hang the task forever),
REM   - writes the ADAM copy via the UNC path \\Adam\tbotb (the Z: drive
REM     mapping is per-interactive-session and may be absent here),
REM   - appends all output to backup.log so failures are diagnosable.
REM
REM Registered as scheduled task "BCC Recipes DB Backup". To run by hand:
REM   schtasks /Run /TN "BCC Recipes DB Backup"
REM Interactive one-off backups should use bcc_backup.bat instead.
REM ====================================================================
setlocal
cd /d "C:\Users\john\PycharmProjects\forms"
call "C:\Users\john\PyCharm\venv\Scripts\activate.bat"
echo ==================== scheduled backup %DATE% %TIME% ==================== >> backup.log
REM --verify replays the fresh gz into a throwaway db and compares every
REM table's row count (added to the NIGHTLY 2026-08-24 — the dump had
REM shipped unrestorable twice, and both times nobody noticed because
REM only hand-run backups ever verified). Worth the ~1 min at 3 AM.
python backup_db.py --verify --dest "\\Adam\tbotb\Backups\recipes-db" >> backup.log 2>&1
echo exit code: %ERRORLEVEL% >> backup.log
REM Retention (DR gap G1, CLOSED 2026-10-22): the dated sets had never been
REM pruned - 169 GB / 671 files. prune_backups.py keeps every recipes set from
REM the last 14 days, one a week to 90 days, one a month after; training: 7
REM days then one a month; the newest set of each kind always. ADAM is a
REM Synology with the share's Recycle Bin ON, so a deleted set only moves to
REM #recycle - the second line empties OUR part of it (nothing else in there).
python prune_backups.py --apply --quiet >> backup.log 2>&1
echo prune exit code: %ERRORLEVEL% >> backup.log
del /q "\\Adam\tbotb\#recycle\Backups\recipes-db\recipes_20*" "\\Adam\tbotb\#recycle\Backups\recipes-db\training_20*" "\\Adam\tbotb\#recycle\Backups\recipes-db\bcc_20*" >nul 2>&1
REM 2026-12-04: from the engine cut-over (DB_BACKEND=postgres) backup_db.py writes
REM bcc_<stamp>.dump instead (pg_backup.py: pg_dump of bcc, restore-verified into
REM bcc_test); the include filter below carries it to Drive (~2.5 GB a night, 14 days).
REM Offsite tier (2026-08-24, replaces the retired git-side dump): the
REM restore-VERIFIED .sql.gz dumps, and only those, go to Google Drive —
REM rolling 14 days (~1GB). The fat .db copies and env.backup (PLAINTEXT
REM API keys — must never leave ADAM unencrypted) are excluded by the
REM include filter. rclone remote 'gdrive' = drive.file scope, authorized
REM 2026-08-24; config in %%APPDATA%%\rclone\rclone.conf. Own OAuth client
REM ID via bcc_rclone_client_id.ps1 (2026-10-14; the shared one is rate-
REM limited nightly and retires in 2026) - see docs/disaster-recovery.md G4.
"C:\Users\john\bin\rclone.exe" sync "\\Adam\tbotb\Backups\recipes-db" "gdrive:BCC-Backups/recipes-db" --include "recipes_*.sql.gz" --include "bcc_*.dump" --include "bcc_*.counts.json" --max-age 14d --delete-excluded --stats-one-line >> backup.log 2>&1
echo cloud sync exit code: %ERRORLEVEL% >> backup.log
REM Project-directory MIRROR (2026-08-24 DR audit): everything the other
REM tiers miss — generated\ (2.1GB of images incl. IRREPLACEABLE user
REM hero uploads), input\ exports, bats, working tree + .git. Rolling
REM mirror (/MIR), not timestamped. Live SQLite files are EXCLUDED: their
REM consistent copies come from backup_db.py above (a robocopy of an open
REM WAL db can be torn); page_cache.db is a regenerable fetch cache and
REM __pycache__ is noise. robocopy exit codes 0-7 = success.
robocopy "C:\Users\john\PycharmProjects\forms" "\\Adam\tbotb\Backups\forms-mirror" /MIR /R:1 /W:2 /NFL /NDL /NP ^
  /XF recipes.db recipes.db-wal recipes.db-shm page_cache.db media.db training.db recipes.sqbpro identifier.sqlite ^
  /XD __pycache__ .venv pg_snapshots >> backup.log 2>&1
echo project mirror exit code: %ERRORLEVEL% (0-7 = ok) >> backup.log
REM recipe-core: a sibling EDITABLE dependency (requirements-frozen.txt
REM line '-e c:\users\john\pycharmprojects\recipe-core') that lives
REM OUTSIDE forms\ — found by the 2026-08-24 restore drill when pip on
REM the target machine could not resolve it. Not a git repo; this mirror
REM line is its ONLY backup.
robocopy "C:\Users\john\PycharmProjects\recipe-core" "\\Adam\tbotb\Backups\recipe-core-mirror" /MIR /R:1 /W:2 /NFL /NDL /NP /XD __pycache__ *.egg-info >> backup.log 2>&1
echo recipe-core mirror exit code: %ERRORLEVEL% (0-7 = ok) >> backup.log
REM BAILEY warm-standby refresh (2026-08-25): the -WithDbs sync rides the
REM nightly, ORDERED AFTER the backup so it ships the copies made minutes
REM ago. Stops BAILEY's staging server, lays in the fresh set, restarts
REM the BCC-Drill task, health-checks. Best-effort: BAILEY being off must
REM not fail the backup run (the sync script exits nonzero on its own).
REM 2026-09-11 cut-over: this bat now also runs ON BAILEY (same task name).
REM The warm-standby push only makes sense FROM MARLEY_SVR — on BAILEY it
REM would stop its own server and copy from a share it cannot reach.
REM 2026-10-03: BAILEY has no DHCP reservation. After a reboot it came back on
REM a new address and MARLEY's resolver kept serving the old one for the whole
REM window (eleven "connection failed" attempts). Flush the cache so the
REM 'bailey' rclone remote (configured by HOSTNAME) resolves fresh each night.
REM Delayed expansion: %%ERRORLEVEL%% inside a ( ) block is expanded when cmd
REM PARSES the block, before the sync runs - it printed 0 on every failure.
setlocal enabledelayedexpansion
REM 2026-10-21: the successor box is MARLEY2 (playbook step 6 gives it this
REM task); it pushes to BAILEY exactly as MARLEY_SVR did. BAILEY itself and any
REM other host still skip.
REM 2026-12-01 reverse standby: BAILEY is live since the 11-30 flip and feeds
REM MARLEY_SVR (warm: its BCC service Manual, no tunnel, no tasks). The markers
REM are "standby sync ..." now; backup_check.py reads those.
set "BCC_STANDBY="
if /I "%COMPUTERNAME%"=="BAILEY" set "BCC_STANDBY=MARLEY_SVR"
if /I "%COMPUTERNAME%"=="MARLEY_SVR" set "BCC_STANDBY=BAILEY"
if /I "%COMPUTERNAME%"=="MARLEY2" set "BCC_STANDBY=BAILEY"
if "%BCC_STANDBY%"=="" (
  echo standby sync skipped: running on %COMPUTERNAME% >> backup.log
) else (
  ipconfig /flushdns >nul 2>&1
  powershell -NoProfile -ExecutionPolicy Bypass -File "C:\Users\john\PycharmProjects\forms\bcc_sync_standby.ps1" -Standby !BCC_STANDBY! -WithDbs >> backup.log 2>&1
  echo standby sync exit code: !ERRORLEVEL! >> backup.log
)
endlocal
REM Mirror + media + freshest training copy go OFFSITE too (2026-08-24,
REM closes DR gap G2 — the fire scenario previously lost all three).
REM env.backup stays OFF the cloud by policy (plaintext keys; the offsite
REM key copy is the password manager). Training uses a 2-day age window
REM so the cloud holds the newest copy or two, not the whole dated trail.
REM og-thumbs EXCLUDED from the cloud tier (2026-09-30): 13,261 files / 3.1 GB of
REM regenerable publisher thumbnails (re-cooped from the source pages), 93% of
REM the mirror's bulk. Listing a directory that size trips Google Drive's query
REM quota and rclone then retries for HOURS - the 09-19 and 09-29 runs were
REM killed at the task's time limit with the core work long done. The ADAM
REM mirror above still carries them. The user hero uploads live elsewhere in
REM generated\ and stay in the cloud copy. Retries are bounded for the same reason.
"C:\Users\john\bin\rclone.exe" sync "\\Adam\tbotb\Backups\forms-mirror" "gdrive:BCC-Backups/forms-mirror" --exclude "generated/og-thumbs/**" --retries 2 --low-level-retries 5 --stats-one-line >> backup.log 2>&1
echo cloud mirror exit code: %ERRORLEVEL% >> backup.log
"C:\Users\john\bin\rclone.exe" sync "\\Adam\tbotb\Backups\recipes-db" "gdrive:BCC-Backups/db-latest" --include "media_latest.db" --include "training_*.db" --max-age 2d --delete-excluded --stats-one-line >> backup.log 2>&1
echo cloud media/training exit code: %ERRORLEVEL% >> backup.log
endlocal
