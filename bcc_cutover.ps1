# bcc_cutover.ps1 — move BCC from SQLite to PostgreSQL on this machine (migration plan
# §6 step 6). Run it through bcc_cutover.bat, which asks for administrator rights.
#
#   1. preflight: Postgres up, BCC_PG_DSN set, not already on Postgres, no job running
#   2. pause every enabled "BCC*" scheduled task (re-enabled at the end, whatever happens)
#   3. stop the BCC service: from here nothing writes the SQLite files
#   4. a last SQLite backup to ADAM (verified): the rollback point
#   5. pgmigrate run --drop: every app database (recipes, page_cache, training, media)
#      into `bcc`, then pgmigrate's own row-for-row verify
#   6. restart PostgreSQL (applies max_connections = 200, staged 2026-12-04)
#   7. .env: DB_BACKEND=postgres (old .env kept as .env.pre-cutover)
#   8. start BCC and prove it: answers, and serves the master recipe count Postgres holds
#
# A failure in 1-6 leaves BCC on SQLite: the service is started again on the old files
# and the tasks re-enabled. ROLLBACK after the switch: set DB_BACKEND=sqlite in .env (or
# copy .env.pre-cutover back) and run bcc_restart.bat; anything saved on Postgres since
# must be copied by hand. recipes.db and the other files stay on disk, untouched.
$ErrorActionPreference = "Continue"
$root = "C:\Users\john\PycharmProjects\forms"
$py   = "C:\Users\john\PyCharm\venv\Scripts\python.exe"
$log  = "$root\cutover.log"
$svc  = "BCC"
$pgsvc = "postgresql-x64-18"
Set-Location $root
function Say($m) { $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')  $m"; Write-Host $line; Add-Content -Path $log -Value $line }
function EnvValue($name) {
    $l = Select-String -Path "$root\.env" -Pattern "^\s*$name\s*=" | Select-Object -First 1
    if ($l) { return ($l.Line -split '=', 2)[1].Trim().Trim('"').Trim("'") } else { return "" }
}

$paused = @()
function Resume-Tasks {
    foreach ($t in $script:paused) {
        Enable-ScheduledTask -TaskPath $t.TaskPath -TaskName $t.TaskName | Out-Null
        Say "  task re-enabled: $($t.TaskName)"
    }
}
function Abort($why) {
    Say "ABORTED: $why"
    Say "BCC stays on SQLite. Starting the service on the old files."
    Start-Service $svc -ErrorAction SilentlyContinue
    Resume-Tasks
    Say "service ${svc}: $((Get-Service $svc).Status). Nothing was switched."
    Read-Host "Press Enter to close"
    exit 1
}

Say "==================== BCC cut-over to PostgreSQL on $env:COMPUTERNAME ===================="
# --- 1. preflight -------------------------------------------------------------------
if ((Get-Service $pgsvc -ErrorAction SilentlyContinue).Status -ne "Running") { Abort "$pgsvc is not running" }
if (-not (EnvValue "BCC_PG_DSN")) { Abort "BCC_PG_DSN is not in .env" }
if ((EnvValue "DB_BACKEND").ToLower() -eq "postgres") { Say "DB_BACKEND is already postgres: nothing to do."; Read-Host "Press Enter"; exit 0 }
$jobs = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object {
    $_.CommandLine -match '-m jobs|process_batch|backup_db|pgmigrate' })
if ($jobs.Count) {
    $jobs | ForEach-Object { Say "  running: pid $($_.ProcessId) $($_.CommandLine)" }
    Say "ABORTED before touching anything: a job is running. Let it finish (or stop it) and run this again."
    Read-Host "Press Enter to close"; exit 1
}
Say "preflight ok: $pgsvc running, BCC_PG_DSN set, no job running"

# --- 2. pause scheduled tasks -------------------------------------------------------------
$paused = @(Get-ScheduledTask | Where-Object { $_.TaskName -like "BCC*" -and $_.State -ne "Disabled" })
foreach ($t in $paused) { Disable-ScheduledTask -TaskPath $t.TaskPath -TaskName $t.TaskName | Out-Null; Say "  task paused: $($t.TaskName)" }

# --- 3. stop BCC ---------------------------------------------------------------------------
Say "stopping service $svc"
Stop-Service $svc -Force
$deadline = (Get-Date).AddSeconds(30)
while ((Get-Date) -lt $deadline -and (Get-NetTCPConnection -LocalPort 8009 -State Listen -ErrorAction SilentlyContinue)) { Start-Sleep 1 }
Say "service ${svc}: $((Get-Service $svc).Status)"

# --- 4. last SQLite backup (the rollback point) -------------------------------------------
Say "last SQLite backup to ADAM (verified) ..."
$env:DB_BACKEND = "sqlite"
& $py backup_db.py --verify --dest "\\Adam\tbotb\Backups\recipes-db" 2>&1 | ForEach-Object { Say "  $_" }
if ($LASTEXITCODE -ne 0) { Abort "the SQLite backup failed (exit $LASTEXITCODE): no rollback point, so no switch" }

# --- 5. load Postgres ----------------------------------------------------------------------
Say "pgmigrate run --drop into bcc (recipes + page_cache + training + media), then verify ..."
$env:PYTHONIOENCODING = "utf-8"
& $py -u -m pgmigrate run --sqlite recipes.db --dsn (EnvValue "BCC_PG_DSN") --drop 2>&1 | ForEach-Object { Say "  $_" }
if ($LASTEXITCODE -ne 0) { Abort "pgmigrate run/verify failed (exit $LASTEXITCODE)" }
Say "pgmigrate: loaded and verified"

# --- 6. restart PostgreSQL -----------------------------------------------------------------
Say "restarting $pgsvc (max_connections 200); DPI, F2N and MBG reconnect by themselves"
Restart-Service $pgsvc -Force
Start-Sleep 5
if ((Get-Service $pgsvc).Status -ne "Running") { Abort "$pgsvc did not come back" }

# --- 7. switch -----------------------------------------------------------------------------
Copy-Item "$root\.env" "$root\.env.pre-cutover" -Force
$envText = Get-Content "$root\.env" -Raw
if ($envText -match '(?m)^\s*DB_BACKEND\s*=.*$') { $envText = $envText -replace '(?m)^\s*DB_BACKEND\s*=.*$', 'DB_BACKEND=postgres' }
else { $envText = $envText.TrimEnd() + "`r`n# engine cut-over $(Get-Date -Format 'yyyy-MM-dd HH:mm'): rollback = sqlite here + bcc_restart.bat`r`nDB_BACKEND=postgres`r`n" }
Set-Content -Path "$root\.env" -Value $envText -NoNewline
Say ".env: DB_BACKEND=postgres (previous .env kept as .env.pre-cutover)"
Remove-Item Env:\DB_BACKEND -ErrorAction SilentlyContinue

# --- 8. start and prove ---------------------------------------------------------------------
Say "starting service $svc on Postgres"
Start-Service $svc
$up = $false
for ($i = 0; $i -lt 60; $i++) {
    try { if ((Invoke-WebRequest -Uri "http://127.0.0.1:8009/branding" -UseBasicParsing -TimeoutSec 5).StatusCode -eq 200) { $up = $true; break } } catch {}
    Start-Sleep 2
}
if (-not $up) {
    Say "!! BCC does not answer on Postgres. ROLLING BACK to SQLite."
    Copy-Item "$root\.env.pre-cutover" "$root\.env" -Force
    Restart-Service $svc -Force
    Resume-Tasks
    Say "rolled back: .env restored, service restarted on SQLite. Nothing was lost (nothing was written to Postgres by users)."
    Read-Host "Press Enter to close"; exit 1
}
$pgCount = & $py -c "import psycopg,sys; sys.path.insert(0,'.'); import pg_backup; c=psycopg.connect(pg_backup.dsn()); print(c.execute('select count(*) from master_recipes where user_id = 0').fetchone()[0])"
try {
    $served = (Invoke-RestMethod -Uri "http://127.0.0.1:8009/recipes/search?user_id=0&limit=1&facets=0" -TimeoutSec 30).total
} catch { $served = "error: $($_.Exception.Message)" }
Say "BCC answers on Postgres. master recipes: Postgres holds $pgCount, the search serves $served"
Resume-Tasks
Say "==================== cut-over done ===================="
Say "rollback, if needed: DB_BACKEND=sqlite in .env (or copy .env.pre-cutover over .env), then bcc_restart.bat"
Read-Host "Press Enter to close"
