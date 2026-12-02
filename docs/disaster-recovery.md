# Disaster Recovery — the whole scheme

> **Current state: §7 (2026-12-02, BAILEY live, MARLEY_SVR warm standby).** §1–§6
> and §8 are the history; times and hosts in them are as they were then.

**Written 2026-08-24**, the day the scheme was completed: the git-side dump was
retired (repo 1.6GB → 31MB), the offsite tier moved to Google Drive, the nightly
gained `--verify`, and the DR audit found and closed two unprotected assets
(`media.db`, `generated/`). Context that motivates all of it:
[[project_host_thermal_shutdowns]] — this host is a confirmed-degrading 13th-gen
Intel with an RMA pending. Machine death is not hypothetical here.

---

## 1. What state exists, and where it lives

Everything the system is lives in one of these places:

| asset | what it is | size | replaceable? |
|---|---|---|---|
| working tree (code, forms, docs, bats, `input/` exports) | the application | ~50MB | git |
| `recipes.db` | THE database: recipes, dishes, domains, jobs, embeddings | ~465MB | **no** |
| `training.db` | is-recipe corpus, gold human labels | ~580MB | **no** |
| `media.db` | page screenshots + TTS audio blobs | ~360MB | partly (anti-bot & user-browser captures are not) |
| `generated/` | og-thumbs, **user-uploaded hero images**, generated art | ~2.1GB | thumbs mostly; **uploads no** |
| `.env` | every API key we hold (Anthropic, OpenAI, Moz, SEMrush, ScaleSERP, unblocker, mail…) | 4KB | painfully (re-issue per vendor) |
| `page_cache.db` | raw fetched pages, 5-day serving TTL | ~950MB | yes — it is a cache, deliberately unprotected |
| `.venv` / PyCharm venv | Python environment | 51MB+ | yes — `requirements-frozen.txt` |
| logs/ | job + server logs | ~60MB | diagnostic only |

Plus configuration that is NOT files in this tree (see §5 rebuild list): the NSSM
service "BCC", the Windows scheduled task "BCC Recipes DB Backup", the rclone
remote `gdrive`, the Cloudflare tunnel (recipes.tbotb.com → :8009), and ADAM's
share `\\Adam\tbotb`.

---

## 2. The protection tiers

### Tier 0 — git + GitHub (code, continuous)
The working tree, pushed on every substantive commit to
`github.com/leaddog99/forms`. **Code only** since 2026-08-24: the dump was
untracked (step A) and all 29 historical dump blobs purged via `git filter-repo`
+ force-push (step B) — `.git` went 1.6GB → 31MB. The dump's offsite role moved
to Tier 3. `input/semrush/` exports ARE tracked (they are inputs, not artifacts).

### Tier 1 — the nightly chain (Windows Task Scheduler, 3:00 AM)
Task **"BCC Recipes DB Backup"** → `bcc_backup_scheduled.bat` → everything below,
appended to `backup.log`. Run by hand anytime: `schtasks /Run /TN "BCC Recipes DB Backup"`.

1. **`backup_db.py --verify --dest \\Adam\tbotb\Backups\recipes-db`**
   - regenerates `recipes.sql.gz` (stable-key-ordered dump; vec0/fts5 virtual
     tables excluded BY CLASS — they rebuild from tables that are in the dump)
   - copies to ADAM, timestamped: `recipes_<ts>.db` + `recipes_<ts>.sql.gz`
     (each with `PRAGMA integrity_check`), `training_<ts>.db`
   - **rolling** single copies: `media_latest.db` (added 2026-08-24) and
     `env.backup` (plaintext — ADAM is our LAN; the off-site key copy is the
     password manager, a human responsibility)
   - **`--verify` replays the fresh gz into a throwaway DB and compares every
     table's row count.** In the NIGHTLY since 2026-08-24 — the dump shipped
     unrestorable TWICE (generated columns 2026-07-22; fts5 2026-08-20) and both
     times nobody noticed for days because only hand-run backups verified.
     *A backup nobody restores is a hypothesis.* Look for `RESTORE OK` in
     `backup.log` every morning.
2. **Offsite: rclone → Google Drive**, three folders under `gdrive:BCC-Backups/`:
   - `recipes-db/` — `recipes_*.sql.gz`, rolling 14-day window (~1.8GB)
   - `forms-mirror/` — the full project mirror (code + `generated/` incl. hero
     uploads + `input/`), rolling
   - `db-latest/` — `media_latest.db` + the freshest `training_*.db` (2-day window)
   `env.backup` stays OFF the cloud by policy — the offsite key copy is the
   password manager. Remote `gdrive` = `drive.file` scope (rclone sees only its
   own files), authorized 2026-08-24, token in `%APPDATA%\rclone\rclone.conf`.
   Total offsite ≈ 5GB against a 5TiB quota.
3. **Project mirror: robocopy `/MIR` → `\\Adam\tbotb\Backups\forms-mirror`.**
   Everything the other tiers miss — `generated/` (the irreplaceable hero
   uploads), `input/`, bats, docs, the working tree AND `.git`. Live SQLite
   files are excluded (their consistent copies come from step 1; a robocopy of
   an open WAL database can be torn), as are `page_cache.db`, `__pycache__`,
   `.venv`. Seeded 2026-08-24 (2.3GB, 77s over LAN); nightly incremental.

### What each tier answers
- *bad code change* → Tier 0 (git revert)
- *corrupted / mis-migrated DB* → Tier 1 ADAM copies (or dump replay)
- *this machine dies* → Tier 1 (ADAM has everything) + Tier 0
- *machine AND ADAM die* (fire/theft) → Drive (dumps + mirror + media/training)
  + password manager keys + GitHub code. Since 2026-08-24 this loses only the
  page cache and up to one day of everything else.

---

## 3. Recovery playbooks

### A. Roll back a bad DB state (machine fine)
```
Stop-Service BCC        # (admin; or bcc_restart.bat knows the dance)
copy \\Adam\tbotb\Backups\recipes-db\recipes_<ts>.db  C:\Users\john\PycharmProjects\forms\recipes.db
Start-Service BCC
```
Timestamped copies exist for every nightly (03:00) plus any hand-run. The `.db`
copy is byte-identical and instant. Verify: PID start time, then
`scripts/check_embeddings.py`.

### B. Restore from the dump instead (no .db copy trusted / cross-checking)
```
gunzip -c recipes_<ts>.sql.gz | sqlite3 recipes.db
```
The dump has no vec0/fts5 tables — **on first server start** `ensure_vec_tables`
rebuilds the vector indexes from the embedding BLOBs (which ARE in the dump) and
`master_recipes_fts` rebuilds via its own triggers. Then run
`python backup_db.py --verify` against the restored DB as a sanity loop.

### C. This machine dies (ADAM alive) — full rebuild
1. New Windows box; install Python 3.13, git.
2. `git clone http://github.com/leaddog99/forms` into `C:\Users\<user>\PycharmProjects\forms`
   — or copy `\\Adam\tbotb\Backups\forms-mirror` wholesale (it includes `.git`
   AND `generated/` + `input/`, which the clone does not).
3. Databases from ADAM: newest `recipes_<ts>.db` → `recipes.db`; newest
   `training_<ts>.db` → `training.db`; `media_latest.db` → `media.db`.
   (`page_cache.db` — don't: it refills itself.)
4. `env.backup` → `.env`.
5. `pip install -r requirements-frozen.txt` (into a venv; the service bat
   activates `C:\Users\john\PyCharm\venv`, adjust paths or recreate there).
6. Recreate the moving parts from §5.
7. Prove it: server answers on :8009, `/dish-coverage` loads, save one recipe,
   `python backup_db.py --verify`, `python scripts/check_embeddings.py`.

### D. Machine AND ADAM die — the fire scenario
What survives: GitHub (code), Google Drive (14 days of verified dumps), the
password manager (keys — if maintained, see G3).
1. Steps C.1–C.2 via GitHub clone.
2. `rclone` re-auth (2 minutes, any browser) → pull the newest dump →
   playbook B replay.
3. Recreate `.env` from the password manager.
4. Pull the rest of Drive: `forms-mirror/` (restores `generated/` incl. hero
   uploads, `input/`, the working tree), `db-latest/` (`media_latest.db` →
   `media.db`, newest `training_*.db` → `training.db`).
5. Losses: `page_cache.db` (refills itself) and up to one day of deltas.
   The RECIPES — the thing the product is — come back whole.

---

## 4. Verification — why we believe any of this
- **Nightly `RESTORE OK`** in backup.log (dump replayed, all row counts match).
- `PRAGMA integrity_check` on every timestamped copy at copy time.
- `scripts/check_embeddings.py` — the on-demand data-rot sweep (vectors ↔ rows).
- The mirror and Drive sync log their outcomes to backup.log with exit codes.
- History says verification is the whole game: both dump failures were silent
  for days precisely because nothing replayed them.

---

## 5. The moving parts a rebuild must recreate

| part | recreation |
|---|---|
| NSSM service **BCC** | nssm binary at `C:\tools\nssm\...\win64\nssm.exe`; `nssm install BCC` pointing at the venv python + uvicorn on :8009 (inspect current config anytime: `nssm dump BCC`); StartMode=Auto. `bcc_restart.bat` / `bcc_start.bat` in the repo encode the runtime invocation. |
| Task **"BCC Recipes DB Backup"** | `schtasks /Create /TN "BCC Recipes DB Backup" /TR "C:\...\forms\bcc_backup_scheduled.bat" /SC DAILY /ST 01:30` (on BAILEY since 11-30, run whether or not john is logged on; needs his password once). With it: **"BCC Backup Check"** (`bcc_backup_check.bat`, daily 06:00) and **"BCC Dish Schedule"** (`bcc_schedule.bat`, hourly). Also `cmdkey /add:Adam ...` as john, or the nightly cannot reach ADAM. |
| rclone remote **gdrive** | Since 2026-10-29 the remote runs on OUR OWN OAuth client (Google Cloud project "BCC Backups", Desktop client "rclone BCC nightly"); its client JSON lives in the password manager. Recreate: `rclone config create gdrive drive scope drive.file client_id=<id> client_secret=<secret>` + browser OAuth (2 min). Without the JSON, make a new Desktop client in that project (console → Google Auth Platform → Clients). Binary: winget `Rclone.Rclone`, copy at `C:\Users\john\bin\rclone.exe`. **`drive.file` means a new client cannot see the old client's folder** — re-seed from ADAM (`bcc_rclone_client_id.ps1` does exactly that). |
| Cloudflare tunnel | Since 11-30 the BCC hostnames ride BAILEY's `bestcooksclub` tunnel (shared with f2n, mbg, DPI), all → `http://127.0.0.1:8009`; MARLEY_SVR's `recipes` tunnel is kept, empty, for failover (§7). Hostnames are moved between tunnels in the Cloudflare dashboard, not by reinstalling cloudflared ([[project_cloudflare_tunnel]]); config lives with cloudflared, NOT in this repo. |
| Playwright browser | `python -m playwright install chromium` inside BCC's venv; the build must match BCC's playwright version (1161 for 1.51.0), whatever other apps installed. |
| ADAM share | `\\Adam\tbotb` reachable (Z: mapping is per-session; the bat uses UNC on purpose). |
| Windows watchdog bits | `kernel_power_check.bat`, `bcc_schedule.bat` — see docs/host-stability-and-watchdog.md. |

---

## 6. Known gaps and standing decisions

- **G1 — CLOSED 2026-10-22.** `Backups\recipes-db` had reached 169 GB / 671 files
  (every nightly set since 2026-05-30, never pruned). `prune_backups.py` now runs in
  the nightly right after the backup: recipes sets — all of the last 14 days, one a
  week (the week's latest) to 90 days, one a month after; training — all of the last
  7 days, then one a month; the newest set of each kind always; env.backup,
  media_latest.db and anything not a dated set untouched. First run deleted 304 sets
  / 553 files / 131 GB; ADAM free went 131 → 262 GB. ADAM's share has the Synology
  Recycle Bin on, so a deleted set only MOVES to `#recycle` — the nightly also empties
  `#recycle\Backups\recipes-db` (949 recycled sets were sitting there). Dry run:
  `python prune_backups.py` (no flags) prints what would go.
- **G2 — CLOSED 2026-08-24**, the day it was found: media.db, generated/ and the
  freshest training.db now ride to Drive nightly (`forms-mirror/` +
  `db-latest/`). Residual: the cloud holds ONE rolling copy of each — dated
  history offsite exists only for the 14 dump days.
- **G3 — `.env` off-site = the password manager**, by declared policy. That copy
  is maintained by a human, not by any job. Keep it true.
- **G4 — rclone's shared Google client_id retires "during 2026"**, and it is why
  the forms-mirror cloud stage fails `403 rateLimitExceeded` most nights (every
  rclone user shares one project's per-minute quota). Fix = our own OAuth client
  + `bcc_rclone_client_id.ps1` (2026-10-14). NOT a plain `config update`: the
  remote's `drive.file` scope ties each file to the client that created it, so a
  new client cannot see the old folder — the script seeds a second remote first,
  then renames it into place. Console checklist (one-time, ~10 min, as the same
  Google account rclone was authorized with):
  1. console.cloud.google.com → new project (e.g. "BCC Backups").
  2. APIs & Services → Library → "Google Drive API" → Enable.
  3. Google Auth Platform → Overview → Get started: app name, support email,
     audience **External**, contact email → Create.
  4. Google Auth Platform → Clients → Create client → type **Desktop app** →
     copy the Client ID (`…apps.googleusercontent.com`) and Client secret.
  5. Google Auth Platform → Audience → **Publish app**. A project left in
     "Testing" expires its refresh tokens after 7 days and the nightly would
     break weekly. `drive.file` is a non-sensitive scope: no verification needed,
     the one-time "unverified app" screen is passed with Advanced → continue.
     **Publish stays greyed ("complete your configuration on the Branding
     page") until Branding carries an Application home page, an Application
     privacy policy link AND an Authorized domain, saved** (learned 2026-10-29;
     the wizard does not ask for them). Ours: https://recipes.tbotb.com/,
     https://recipes.tbotb.com/forms/privacy.html, tbotb.com.
     DONE 2026-10-29: project "BCC Backups" (bcc-backups-513120), Drive API
     on, consent screen External, Desktop client "rclone BCC nightly",
     app In production. Step 6 (the script, with the client ID + secret)
     is the remaining half.
  6. On MARLEY, in your own PowerShell window: `.\bcc_rclone_client_id.ps1`
     (prompts for ID + secret, opens the browser, seeds ~7 GB, renames the remote).
  7. Trash the OLDER `BCC-Backups` folder in drive.google.com (the new client
     cannot see it; it still counts against storage), then
     `rclone config delete gdrive-shared`.
  Proof = the next 03:00 run: no "shared client_id" NOTICE, `cloud mirror exit
  code: 0`, and the 07:00 check's E line still finds last night's dump.
- **G5 — CLOSED 2026-08-24: playbook C was executed for real**, restoring the
  full system onto BAILEY (bare Windows 11 + git only) from backups alone,
  driven over SSH. **~35 minutes wall including three discovered defects; a
  clean re-run is ~20.** Timings: mirror stream 5:00 (2.3GB), four DBs 0:47,
  deps ~4:00, server up and answering inside a minute. End state: search
  serving all 6,742 rows, auth live, Site filter working, and `backup_db.py
  --verify` on the RESTORED db: RESTORE OK, 6,742 embedding BLOBs intact
  (embedding staleness matched the source's own drift — no restore loss).

  **What the drill caught — the entire reason drills exist:**
  1. `recipe-core` — a sibling EDITABLE dependency outside forms/, not a git
     repo, backed up NOWHERE. pip on the target could not resolve it and the
     app would never have booted. Now nightly-mirrored
     (`Backups/recipe-core-mirror`) and in this inventory.
  2. `requirements-frozen.txt`'s `-e c:\users\...` line: modern pip eats the
     backslashes as escapes. Fixed to forward slashes in the file itself.
  3. A server launched via a task created from an SSH session dies when that
     session closes. `/RU SYSTEM` detaches it — and is why production uses
     NSSM, which the cutover must recreate (§5).
  4. BAILEY has no SMB credentials for ADAM — restore streamed via a relay
     host. A cutover must grant the new host ADAM access or its own nightly
     backups fail silently.

  BAILEY stays fresh during the soak via `bcc_sync_standby.ps1 -Standby BAILEY`
  (parameterised 2026-10-17; `-Standby MARLEY2` feeds the new desktop) — one-way
  incremental rclone-over-SFTP (code+assets live; `-WithDbs` stops the
  server, lays in the newest ADAM backup set, restarts; `-FreshBackup`
  snapshots first). BAILEY runs a complete, verified, parallel instance
  (task `BCC-Drill`, SYSTEM, port 8009) — the staging half of the migration off the RMA-pending
  host. Cutover remains a separate deliberate step: write-freeze, final delta
  restore, NSSM + scheduled tasks + rclone + tunnel move, DNS/tunnel flip.

---

## 7. The scheme as it stands — 2026-12-02, BAILEY live (read this first; §1–§6 and §8 are the history)

**BCC moved to BAILEY on 2026-11-30.** The roles of the two machines swapped: BAILEY
is the primary, MARLEY_SVR is the warm standby. The plan and the flip day are in
`docs/bcc-to-bailey-migration-plan.md`; the generic steps for any new host are in
`docs/new-host-cutover-playbook.md`.

**Five places hold state.**
- **BAILEY** (primary). It runs the recipes app (NSSM service `BCC`, :8009), the
  three BCC tasks and the Cloudflare tunnel `bestcooksclub`. That one tunnel carries
  recipes.tbotb.com, bestcooksclub.com, www.bestcooksclub.com, bestcooks.club,
  www.bestcooks.club and bailey.tbotb.com (all to `http://127.0.0.1:8009`), plus
  f2n, mbg and DPI. BAILEY also owns the kits (llmkit, imagekit) and holds the
  Postgres databases `bcc` and `bcc_test` (migration steps 1–3; nothing reads them
  yet, so they carry no production data).
- **MARLEY_SVR** (warm standby, 192.168.1.196, Windows login `johnlandry`). Fed
  nightly from BAILEY. Its `BCC` service is set to Manual and is running, its
  Cloudflared service is Disabled, and its three BCC tasks are disabled. Its own
  tunnel, `recipes`, still exists in Cloudflare but carries no routes.
- **ADAM**, the NAS (`\\Adam\tbotb`): every nightly set, both mirrors.
- **Google Drive** (offsite), shared sign-in with DPI on BCC's own OAuth client.
- **GitHub** (code).

MARLEY-OLD is off the LAN until its decommission list is done.

**What protects what:**

| asset | where it lives | protection | cadence | proof |
|---|---|---|---|---|
| recipes.db, training.db | BAILEY | `backup_db.py --verify` → ADAM dated sets: an online-backup snapshot with a full integrity check, a SHA-256 match and a `.verified` note, and a dump replayed statement by statement and row-counted | 01:30 nightly | `RESTORE OK` in backup.log; 06:00 check A/B/C |
| media.db, .env | BAILEY | rolling single copies on ADAM (`media_latest.db` snapshotted like the others, `env.backup`); the .env offsite copy is the password manager (G3) | nightly / human | check A |
| generated/ (hero uploads), input/, docs, bats, .git | BAILEY | robocopy `/MIR` → ADAM `forms-mirror`; rclone → Drive `BCC-Backups/forms-mirror/` | nightly | mirror exit codes; check E |
| recipes dumps offsite | — | rclone → Drive `BCC-Backups/recipes-db/` (14 days) + `db-latest/` (media + newest training) | nightly | check E |
| ADAM retention | ADAM | `prune_backups.py` (14 days all / weekly to 90 / monthly after; training 7 days then monthly) + `#recycle` emptied | nightly, after the backup | `prune exit code: 0` |
| warm standby | MARLEY_SVR | `bcc_sync_standby.ps1 -Standby MARLEY_SVR -WithDbs`: code and assets, then the newest VERIFIED ADAM set, stopping and restarting its server | nightly in the bat | check D: MARLEY_SVR answers 200 and serves exactly the snapshot's recipe count |
| code | GitHub `leaddog99/forms` | push on every substantive commit, made ON BAILEY (MARLEY_SVR's tree only receives) | continuous | — |
| the kits (llmkit, imagekit) | BAILEY owns, commits, pushes | GitHub (`leaddog99/llmkit`, `leaddog99/imagekit`); never mirrored between machines | per commit | — |
| recipe-core | BAILEY, **no git repo anywhere** | ADAM `recipe-core-mirror` (nightly) + carried to MARLEY_SVR by the standby script | nightly | mirror exit code |
| f2n, mbg, DPI | BAILEY only | GitHub; DPI has its own nightly (`DPI DB Backup` 02:30, `DPI Backup Check` 07:00); f2n has `F2N DB Backup` 04:00. These are those apps' own business, not covered here. | — | — |
| whole machine | — | **no image of BAILEY exists.** The only image is MARLEY's one-off Veeam image of 2026-10-22. | — | — |

**The nightly chain on BAILEY** (`bcc_backup_scheduled.bat`, task "BCC Recipes DB
Backup", 01:30, runs whether or not john is logged on). The steps run in this
order: backup with verify → prune → Drive `recipes-db` → robocopy project mirror →
robocopy recipe-core mirror → standby sync → Drive `forms-mirror` → Drive
`db-latest`. The bat picks the standby by host name: on BAILEY it feeds
MARLEY_SVR, and on MARLEY_SVR or MARLEY2 it feeds BAILEY. So the same bat is
right on either machine after a failover. It writes "standby sync ..." markers
to backup.log.

The task is not visible to a non-elevated `schtasks /Query` from a session; the
check task reads it fine.

**The morning check** (`backup_check.py`, task "BCC Backup Check", 06:00) judges
OUTCOMES, not exit codes:
- A: the ADAM files are fresh, and the newest snapshot passes a structure check.
- B: last night's log block is complete with no failed stage, and the standby
  section reached "sync done".
- C: the task's result is 0.
- D: the standby (MARLEY_SVR, reached over SSH to its own port 8009) serves the
  snapshot's exact recipe count.
- E: last night's dump is on Drive.

Any failure sends one email to the curator. First fully green night with the
reverse standby: 2026-12-02 ("MARLEY_SVR serves last night's snapshot exactly:
20,103 recipes").

**How BAILEY reaches MARLEY_SVR.** SSH as `johnlandry@192.168.1.196`. MARLEY_SVR's
sshd sftp subsystem exits 1, so the rclone remote `marley_svr` uses
`server_command` instead. BAILEY reaches ADAM with the password stored by
`cmdkey`. A task started over SSH (`schtasks /Run`) reaches ADAM; an SSH session
itself does not. rclone remotes on BAILEY: `gdrive:`, `marley_svr:`, and
`bailey:`. `bailey:` is a leftover that points at BAILEY itself; nothing uses it
now and it can be deleted.

**Recovery, by what died:**
- **Bad code** → git revert (on BAILEY), restart `BCC` on BAILEY.
- **Bad DB** → playbook A (ADAM `.db`, newest with a `.verified` note) or playbook
  B (dump replay), on BAILEY.
- **BAILEY dies → fail over to MARLEY_SVR**, which already serves last night's
  snapshot:
  1. In the Cloudflare dashboard (Zero Trust → Networks → Tunnels), move the five
     BCC hostnames from `bestcooksclub` to `recipes`. Do NOT stop Cloudflared on
     BAILEY as a way to fail over: that tunnel also carries f2n, mbg and DPI.
  2. On MARLEY_SVR, elevated: set Cloudflared to Automatic and start it; make
     sure `BCC` is running and set it to Automatic.
  3. Re-enable MARLEY_SVR's three BCC tasks. Its bat then tries to feed BAILEY
     and will fail loudly until BAILEY is back.
  4. Loss: anything saved on BAILEY after last night's 01:30 set.
  5. Prove it by content and process, not by a 200 alone (cutover playbook step 8).
  6. Then rebuild BAILEY per playbook C. f2n, mbg and DPI come back from GitHub
     and their own backups.
- **MARLEY_SVR dies** → nothing is down. Check D fails each morning until a new
  standby exists: point the bat's host mapping at another machine and give it an
  rclone remote (see the header of `bcc_sync_standby.ps1`).
- **BAILEY and ADAM die** → fail over to MARLEY_SVR as above (it holds its own
  copy of last night's set), then re-seed ADAM. If MARLEY_SVR is gone too, use
  playbook D from Drive + GitHub + the password manager. That loses the page
  cache and up to one day.
- **Everything dies** → GitHub + Drive + the password manager still hold the
  code, 14 days of verified dumps, the mirror, media/training, the keys and the
  Drive client JSON.

**Standing rules.**
- The dump is verified by replay every night, or it is a hypothesis.
- A standby is loaded only from a set with a `.verified` note.
- `.env` and the Drive client JSON go offsite only through the password manager,
  never the cloud tiers.
- The kits are pulled from GitHub, never mirrored between machines.
- The standby sync is one-way and overwrites the standby: never save work on
  MARLEY_SVR.
- Playwright's browser build is per Python environment and per playwright
  version. BCC wants 1161; a rebuilt host must run
  `python -m playwright install chromium` in BCC's own venv
  (`C:\Users\john\PyCharm\venv`), or page screenshots fail. They did on BAILEY
  from 16:05 to 18:38 on 11-30.
- Drive runs on our own OAuth client (G4): if `rclone lsd gdrive:` ever prints
  the "shared client_id" NOTICE again, the remote has regressed.

**Open at this writing.**
- The older `DPI-Backups` folder in Google Drive is to be deleted (curator).
- Whether the Drive client JSON has left Downloads for the password manager was
  not re-checked after the move.
- MARLEY-OLD decommission list.
- The Postgres databases on BAILEY get a backup tier when the app starts writing
  to them (migration plan step 4 onward); today `backup_db.py` covers SQLite only.
- No machine image of BAILEY.
- BAILEY's three tasks have no time limit or wake-to-run set (asked, not decided).

---

## 8. The scheme on 2026-10-29 (superseded by §7; MARLEY_SVR was primary)

**Five places hold state.** MARLEY_SVR (the restored clone, primary: recipes app,
the three BCC tasks, the tunnel), BAILEY (warm standby of recipes AND the home of
f2n, mbg and the kits), ADAM (the NAS: every nightly set + both mirrors), Google
Drive (offsite), GitHub (code). MARLEY-OLD is off the LAN and stays off until its
decommission list is done (tunnel token, tasks, ssh key, rclone.conf).

**What protects what:**

| asset | where it lives | protection | cadence | proof |
|---|---|---|---|---|
| recipes.db, training.db | MARLEY_SVR | `backup_db.py --verify` → ADAM dated sets; dump replayed and row-counted | 03:00 nightly | `RESTORE OK` in backup.log; 07:00 check A/B/C |
| media.db, .env | MARLEY_SVR | rolling single copies on ADAM (`media_latest.db`, `env.backup`); .env offsite = password manager (G3) | nightly / human | check A |
| generated/ (hero uploads), input/, docs, bats, .git | MARLEY_SVR | robocopy `/MIR` → ADAM `forms-mirror`; rclone → Drive `forms-mirror/` | nightly | mirror exit codes; check E |
| recipes dumps offsite | — | rclone → Drive `recipes-db/` (14 days) + `db-latest/` (media + newest training) | nightly | check E |
| ADAM retention | ADAM | `prune_backups.py` (14 days all / weekly to 90 / monthly after; training 7 days then monthly) + `#recycle` emptied | nightly, after the backup | `prune exit code: 0` |
| warm standby | BAILEY | `bcc_sync_standby.ps1 -Standby BAILEY` (code + assets each night; `-WithDbs` lays in the newest ADAM set, stops/starts its server) | nightly in the bat | check D: 200 + exact recipe count |
| code | GitHub `leaddog99/forms` | push on every substantive commit | continuous | — |
| the kits (llmkit, imagekit) | BAILEY owns, commits, pushes; MARLEY pulls | GitHub (`leaddog99/llmkit`, `leaddog99/imagekit`). NOT mirrored by the standby sync since 2026-10-28 (a one-way mirror had overwritten BAILEY's newer commits) | per commit | — |
| recipe-core | MARLEY_SVR, **no git repo anywhere** | ADAM `recipe-core-mirror` (nightly) + synced to BAILEY by the standby script | nightly | mirror exit code |
| f2n, mbg | BAILEY only | GitHub (`leaddog99/f2n`, `leaddog99/mbg`); **no database tier, no nightly, no offsite beyond GitHub** — they have no production data yet (mbg has no .db) | per commit | — |
| whole machine | MARLEY_SVR | one-off Veeam Agent image (2026-10-22, 175 GB on the SanDisk SSD) — the image the clone was restored from; not refreshed | one-off | the restore itself (2026-10-23) |

**The morning check** (`backup_check.py`, task "BCC Backup Check", 07:00) judges
OUTCOMES, not exit codes: ADAM files fresh and openable (A), last night's log block
complete with no failed stage (B), the task's result 0 (C), BAILEY serving the
snapshot's exact recipe count (D), last night's dump on Drive (E). Any failure →
one email to the curator. Since 2026-10-29 it judges the BAILEY section on its own
markers only, never on a "0 failed" count elsewhere in the block.

**Recovery, by what died:** bad code → git revert. Bad DB → playbook A (ADAM `.db`)
or B (dump replay). MARLEY_SVR dies → BAILEY already serves the last snapshot; cut
the tunnel route over (docs/new-host-cutover-playbook.md), then rebuild a primary
from ADAM per playbook C. MARLEY_SVR AND ADAM die → playbook D from Drive + GitHub
+ the password manager; loses the page cache and up to one day. BAILEY dies → f2n
and mbg come back from GitHub; recipes' standby is rebuilt by the drill (G5, ~20
min). Everything dies → GitHub + Drive + the password manager still hold code,
14 days of verified dumps, the mirror, media/training, the keys, and the Drive
client JSON.

**Standing rules.** The dump is verified by replay every night or it is a
hypothesis. `.env` and the Drive client JSON go offsite only through the password
manager, never the cloud tiers. The kits are pulled from GitHub, never mirrored
between machines. The standby sync is one-way and overwrites the standby. Drive
runs on our own OAuth client (G4): if `rclone lsd gdrive:` ever prints the
"shared client_id" NOTICE again, the remote has regressed.

**Open at this writing.** G4's proof is the first 03:00 after the cut-over (no
NOTICE, `cloud mirror exit code: 0`). DONE 2026-11-10: the older `BCC-Backups`
folder was trashed (10-29), the Drive trash emptied from the Drive page (0 B
trashed, used 33.7 → 8.1 GiB) and `gdrive-shared` deleted from the rclone config;
remotes are now `gdrive:` and `bailey:` only. The Drive client JSON is still
in Downloads — move it to the password manager and delete it there. MARLEY-OLD
decommission list. Host paper still says MARLEY2 in places.

