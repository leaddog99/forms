# BCC → BAILEY migration plan — DRAFT 2026-11-10

*Companion to `docs/new-host-cutover-playbook.md` (10-17, "move first, convert
later") and `docs/postgres-etl.md` (11-09, the ETL). That playbook was written
for a fresh box named MARLEY2; this plan is for BAILEY, which is not fresh: it
already runs BCC as the warm standby (NSSM service `BCC`, port 8009, synced
nightly from MARLEY_SVR), and it already hosts f2n, mbg and dpi on PostgreSQL 18.
Everything below is a proposal. Nothing changes on either box until the
curator approves; the BAILEY half is reviewed by DPI's session (dpi-06). Facts
were read off MARLEY_SVR and, read-only over SSH, off BAILEY on 2026-11-10.*

Every command block is marked with its machine: **▶ ON BAILEY** or
**▶ ON MARLEY_SVR**. Commands are what we would run, not what has been run.

---

## 0. The decision in one paragraph

Move first, convert later — the same order the 10-17 playbook chose, for the
same reason: a host move with identical software is a copy you can verify
byte-for-byte against the frozen source, while a Postgres conversion and a
3,072-dimension re-embed each change behaviour on purpose. Doing the three at
once leaves no way to tell which one broke a search result. BAILEY is already
most of the way through the "move" half (code, venv, service, data copy,
tunnel connector all exist), so the move is a short cut-over (§4) followed by a
one-week soak with BCC still on SQLite (§5). Only then does the Postgres step
run (§6), on BAILEY, from BAILEY's own SQLite copy, with MARLEY_SVR's frozen
file as the comparison engine — and the re-embed is the last stage of that
step, not the first (§7), because the SQLite side cannot hold a 3,072-vector
in its vec0 tables and the thresholds that depend on the embedding space have
to be re-measured against a working Postgres KNN.

---

## 1. Where the two boxes stand today

| | MARLEY_SVR (primary) | BAILEY (standby → target) |
|---|---|---|
| address | 192.168.1.196, Ethernet | 192.168.1.183, Ethernet (cable was out on 11-09/10; Wi-Fi .180 now off) |
| Windows | 11 Home 26300.9818 | 11, 26300.9818 |
| Python | 3.13.1, venv `C:\Users\john\PyCharm\venv` | 3.13.17, same venv path |
| forms repo | `C:\Users\john\PycharmProjects\forms`, `split/enrichment-api` @ 4d90f82 | same path, same branch @ ba3fc32 (11-09; code sync has been failing on three git objects since 10-30, cleared today) |
| siblings | recipe-core (no git), imagekit, llmkit (editable from GitHub) | all three present (BAILEY owns the kits and pushes them) |
| BCC service | NSSM `BCC`, LocalSystem, `-m uvicorn save_recipe_api:app --host 127.0.0.1 --port 8009`, RUNNING | NSSM `BCC`, RUNNING, Automatic (standby instance, port 8009 — **8009 is BCC's own, not free and not a conflict**; f2n 8765, mbg 8766, dpi 8767, all NSSM services needing no logged-in session) |
| tunnel | `Cloudflared` service, tunnel `recipes` → recipes.tbotb.com | `Cloudflared` service RUNNING, tunnel `bestcooksclub` (bailey.tbotb.com; currently 530, connector not registering) |
| data | recipes.db 1.00 GiB · training.db 1.16 GiB · media.db 0.64 GiB · page_cache.db 0.44 GiB | recipes.db (11-10 copy failed; 11-09 set present) · training.db 11-08 · media.db 11-08 · no page_cache |
| scheduled tasks | BCC Recipes DB Backup 02:00 (wake, 2 h) · BCC Backup Check 06:00 (was 07:00 under DST) · BCC Dish Schedule hourly from 00:00 (3 h) · BCC Lock After Autologon | **none of the four** (my first SSH read mis-attributed a row); only `BCC-Drill` (Disabled, the 08-24 drill's cmd-spawned uvicorn — delete it, NSSM owns serving). DPI's tasks: DPI DB Backup 02:30 (~25 min, mostly the Drive upload; catches up after a missed start), DPI Backup Check 07:00. No autologon (`AutoAdminLogon` not set); BAILEY rebooted 18:13 today and came up serving with nobody logged on |
| Playwright | chromium installed | chromium-1243 + headless shell installed |
| PostgreSQL | 17 (unused by the app; scratch cluster only) | **18**, service `postgresql-x64-18`, :5432, pgvector 0.8.7, databases f2n/f2n_test, mbg/mbg_test, dpi/dpi_test |
| psycopg in venv | 3.3.8 (added 11-09, not in requirements-frozen) | **missing** |
| OpenSSH server | **none** (no sshd, nothing on :22) | sshd RUNNING, inbound rule Private |
| disk | — | 136 GB free of 456 |
| .env | 30 keys | present (copied by the nightly sync; last good 11-09) |
| rclone | `C:\Users\john\bin\rclone.exe`; remotes `gdrive:` (own OAuth client, drive.file scope) + `bailey:` | `bin\rclone.exe` present; `rclone.conf` holds `[gdrive]` = **DPI's remote, still on rclone's shared client_id** (retires during 2026) and `[bailey]` (points at itself). BCC's own-client token must not overwrite `[gdrive]` — see §9.o |
| ADAM (`\\Adam\tbotb`) | mapped Z:, cmdkey present, nightly writes | `dir \\Adam\tbotb\Backups` works as john **while logged in**; `cmdkey` shows NO entry for Adam, so a task running with john logged off may fail — see §9.q |

Two things from this table shape the plan. First, BAILEY is already the
rehearsed standby: the 2026-08-24 bare-metal drill built it and the nightly has
kept it fresh; the cut-over is "promote the standby", not "build a box".
Second, BAILEY is a shared host now. The cut-over must not touch f2n, mbg or
dpi, their databases, their ports (dpi on 8767) or their backup window.

---

## 2. Postgres landing zone on BAILEY (§6 uses it; §4 does not)

**Databases and role.** BCC gets its own role `bcc` and two databases, `bcc`
and `bcc_test`, both owned by `bcc`, nothing shared. The reason is mechanical:
`python -m pgmigrate run --drop` executes `DROP SCHEMA public CASCADE` on its
target, so any database it points at is wiped to the schema. `bcc_test` is
where every verify-by-restore lands (the same convention as `dpi_test`), so
the production `bcc` is never the target of a replay.

**Extensions.** pgmigrate needs `vector`, `unaccent` and `pg_trgm`; it issues
`CREATE EXTENSION IF NOT EXISTS` for each at run time and silently falls back
to `real[]` (no index) if `vector` is not creatable. Creating them takes the
superuser once per database. Follow DPI's pattern: a bootstrap script that
takes `POSTGRES_UID`/`POSTGRES_PWD` from the environment or a prompt, never
stores them, and is idempotent. **BCC wants its own bootstrap**
(`scripts/bootstrap_pg.py` in forms), not a shared one: the two apps have
different extension sets and different owners, and a shared script would make
one repo's deploy depend on another repo's file. Keep DPI's convention of
installing extensions into schema `extensions` and set the role's search path
so unqualified `vector` / `unaccent()` in pgmigrate's DDL resolve:

**▶ ON BAILEY** (what the bootstrap does; superuser, once)
```
CREATE ROLE bcc LOGIN PASSWORD '<from the password manager>';
CREATE DATABASE bcc      OWNER bcc ENCODING 'UTF8';
CREATE DATABASE bcc_test OWNER bcc ENCODING 'UTF8';
-- in each of bcc and bcc_test:
CREATE SCHEMA IF NOT EXISTS extensions;
CREATE EXTENSION IF NOT EXISTS vector   SCHEMA extensions;
CREATE EXTENSION IF NOT EXISTS unaccent SCHEMA extensions;
CREATE EXTENSION IF NOT EXISTS pg_trgm  SCHEMA extensions;
GRANT USAGE ON SCHEMA extensions TO bcc;
ALTER ROLE bcc SET search_path = public, extensions;
```
After this, pgmigrate's own `CREATE EXTENSION IF NOT EXISTS` lines are
no-ops and it never needs the superuser. The DSN goes in BAILEY's `.env` as
`BCC_PG_DSN=postgresql://bcc:…@127.0.0.1:5432/bcc` (and `BCC_PG_TEST_DSN` for
`bcc_test`). pgmigrate must be checked for one assumption: it creates
extensions without a `SCHEMA` clause, which would try `public` and fail for a
non-superuser if the bootstrap had not already installed them — fine with the
bootstrap in place, but `load.py` should tolerate the "already exists in
another schema" case explicitly rather than by accident.

**Nothing in §2 happens before the soak is over.** It is listed here because
the bootstrap can be written and reviewed now, offline.

---

## 3. What moves in the "move" half (and what is already there)

Compared with the 10-17 inventory, only the deltas matter on BAILEY:

- **Code**: `git pull` in forms; copy recipe-core once more (no git); kits are
  BAILEY's own and are **not** mirrored (DR doc, 10-28 rule).
- **Data**: the four `.db` files from a frozen MARLEY_SVR (§4.2–4.3);
  `generated/` (2.7 GB, user-uploaded heroes, irreplaceable) and `input/` by
  robocopy or the existing SFTP path. page_cache.db is optional but worth
  carrying (paid fetches, 5-day TTL).
- **Secrets**, by hand, never through the repo: `.env` (the 30 keys — the
  sync already copies it, but verify the copy is current at the freeze);
  `OPENAI_API_KEY` as a User env var; `%APPDATA%\rclone\rclone.conf` (the
  `gdrive` remote's own-client OAuth token — the Drive client JSON goes into
  the password manager first, still owed from 10-29); `C:\Users\john\.ssh\`
  (the `bailey:` remote is useless on BAILEY itself; the key is still wanted
  for whatever stands by next); `cmdkey /add:adam` for `\\Adam\tbotb`; the
  **recipes tunnel token** from Zero Trust → Networks → Tunnels → `recipes` →
  Configure.
- **Runtime**: `pip install "psycopg[binary]"` into BAILEY's venv (3.3.8 on
  MARLEY; add it to requirements-frozen.txt in the same commit); nssm is
  already there (the service exists); Playwright browsers are already there;
  `pre-commit install` if BAILEY will be where commits happen.
- **Tasks**: the four BCC tasks (§4.6), created fresh; delete the drill's
  `BCC-Drill` task (its cmd-spawned uvicorn would fight the service for 8009
  if ever re-enabled).
- **rclone on BAILEY**: BAILEY's `[gdrive]` is DPI's remote on the shared
  client_id. BCC's bat names the remote `gdrive` by string, so either DPI moves
  onto BCC's own OAuth client (same Drive account, one `[gdrive]`, and the
  shared-client retirement stops being DPI's problem too) or BCC's remote is
  added as `gdrive-bcc` and the bat's remote name becomes a variable. Curator
  decision (§9.o); do not overwrite `[gdrive]` either way.
- **Autologon**: needed only because the three john tasks are Interactive and
  the capture walker / Playwright want a desktop. Decision for the curator
  (§9.g): keep the Home-edition autologon + lock-after-logon dance, or
  re-create the tasks as `/RU john /RL HIGHEST` with "run whether user is
  logged on or not" and accept that headed captures need a human to log in.

---

## 4. Cut-over day — promote the standby (one to two hours)

Pick a quiet hour, no batch dishes running (`/jobs` on MARLEY_SVR). DPI's and
the other apps' services on BAILEY are not touched at any step. Each step is
reversible until step 5.

1. **Freeze MARLEY_SVR.**
   **▶ ON MARLEY_SVR**
   ```
   schtasks /Change /TN "BCC Dish Schedule"     /DISABLE
   schtasks /Change /TN "BCC Recipes DB Backup" /DISABLE
   schtasks /Change /TN "BCC Backup Check"      /DISABLE
   powershell -c "Stop-Service BCC; Set-Service BCC -StartupType Disabled"
   ```
   Nothing writes to recipes.db now.
2. **Final consistent set, with a dated rollback copy on ADAM.**
   **▶ ON MARLEY_SVR**
   ```
   python -c "import sqlite3; sqlite3.connect('recipes.db').execute('PRAGMA wal_checkpoint(TRUNCATE)')"
   python backup_db.py --verify --dest \\Adam\tbotb\Backups\recipes-db
   ```
   Wait for `RESTORE OK`.
3. **Final delta to BAILEY** — the existing script, pointed at BAILEY, with
   the databases and a fresh backup:
   **▶ ON MARLEY_SVR**
   ```
   .\bcc_sync_standby.ps1 -Standby BAILEY -WithDbs -FreshBackup
   ```
   It stops BAILEY's `BCC`, lays in the newest ADAM set with size-verified
   copies, syncs code + assets (now that the three locked git objects are
   cleared it reaches its delete pass), copies recipe-core, restarts `BCC`.
   Then robocopy `generated\` and `input\` once more and copy
   `page_cache.db` (server stopped both sides).
4. **Compare.** Row counts of recipes, master_recipes, dishes, domains, jobs,
   users must be equal between MARLEY_SVR's frozen file and BAILEY's; then the
   playbook §2.8 proof on BAILEY (`/auth/me`, form loads, search returns rows,
   `/dish-coverage`, save-and-delete one recipe, `backup_db.py --verify`,
   `scripts\check_embeddings.py` clean, `test_fts_query.py` passes). Expected
   on 2026-11-10: master_recipes 14,239 · recipes 487 · dishes 525 · domains
   529 · jobs 2,976.
5. **Tunnel flip — the point of no easy return.**
   **▶ ON MARLEY_SVR**
   ```
   powershell -c "Stop-Service Cloudflared; Set-Service Cloudflared -StartupType Disabled"
   ```
   **▶ ON BAILEY** (elevated)
   ```
   cloudflared service uninstall
   cloudflared service install <recipes tunnel token>
   ```
   Same tunnel `recipes`, same hostname, no DNS change: within a minute
   `https://recipes.tbotb.com/auth/me` is served by BAILEY (confirm by the
   worker PID in BAILEY's `uvicorn_stdout.log`, and by content, never by a
   200 alone — the 09-12 lesson). The `bestcooksclub` tunnel that carried
   bailey.tbotb.com is then free: keep it as the staging back door pointed at
   whatever stands by next, or delete it. `bcc_link_domain` in system_config
   stays `recipes.tbotb.com`; links already minted keep working.
6. **Give BAILEY the jobs.** Recreate the four tasks (run as john, times as
   MARLEY runs them today; see §8 for the collision check with DPI):
   **▶ ON BAILEY**
   ```
   schtasks /Create /TN "BCC Recipes DB Backup"    /TR "C:\Users\john\PycharmProjects\forms\bcc_backup_scheduled.bat" /SC DAILY  /ST 02:00 /RU john
   schtasks /Create /TN "BCC Backup Check"         /TR "C:\Users\john\PycharmProjects\forms\bcc_backup_check.bat"     /SC DAILY  /ST 06:00 /RU john
   schtasks /Create /TN "BCC Dish Schedule"        /TR "C:\Users\john\PycharmProjects\forms\bcc_schedule.bat"         /SC HOURLY /ST 00:00 /RU john
   schtasks /Create /TN "BCC Lock After Autologon" /TR "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File C:\Users\john\PycharmProjects\forms\bcc_lock_if_idle.ps1" /SC ONLOGON /RU john /DELAY 0001:00
   schtasks /Delete /TN BCC-Drill /F
   ```
   (The lock task only if the curator chooses autologon, §9.f; otherwise the
   first three are created with `/RP` so they run whether john is logged on
   or not.) Then in Task Scheduler: Backup → wake the computer, 2 h limit;
   Check → 20 min; Dish Schedule → 3 h limit. **Run the backup task once with
   john logged OFF** — that is the test of the ADAM credential (§9.q) and of
   the non-interactive choice. **Before enabling the backup task, edit
   `bcc_backup_scheduled.bat` on BAILEY so the standby-sync line no longer
   targets `bailey:`** (a host syncing to itself); point it at the next
   standby or comment it out until there is one. Run the backup task by hand
   once and read `backup.log`: `RESTORE OK`, ADAM copies, `cloud mirror exit
   code: 0`.
7. **Prove the morning after**: the 06:00 check sends no mail; `/jobs` on
   BAILEY shows the hourly schedule running; a dish refresh by name
   (`python -m jobs run dish_refresh <name>`) completes.

---

## 5. After the flip: the soak on SQLite (one week) and what MARLEY_SVR becomes

MARLEY_SVR is the frozen rollback for seven days: `BCC`, `Cloudflared` and
the tasks disabled, box on. (AS DONE: since 12-01 MARLEY_SVR is the warm standby,
fed nightly; the failover steps are in `docs/disaster-recovery.md` §7. Do NOT stop
`Cloudflared` on BAILEY: the hostnames were moved onto BAILEY's `bestcooksclub`
tunnel, which also carries f2n, mbg and DPI. Move the BCC hostnames back to the
`recipes` tunnel in the dashboard instead.) Rollback as first written = stop `Cloudflared` on BAILEY, start it
and `BCC` on MARLEY_SVR, re-enable its tasks; any recipe saved on BAILEY in
between is copied back by hand, so the honest rollback window is the first day
or two. MARLEY_SVR is not to run the long ETL or any unattended batch — it
rebooted six times on 11-09 for reasons not yet found.

After the week there are two options for MARLEY_SVR, and the curator chooses
(§9.e): **(1) the reverse standby** — install OpenSSH Server on it (it has none
today), add BAILEY's key to `administrators_authorized_keys`, create an rclone
remote `marley:` on BAILEY, and let BAILEY's nightly run
`bcc_sync_standby.ps1 -Standby MARLEY` so MARLEY_SVR becomes what BAILEY was;
the SQLite file copy keeps working as a standby mechanism right up to §6, after
which the standby needs the Postgres design in §8; or **(2) decommission** —
the 10-29 decommission list (tunnel token, tasks, ssh key, rclone.conf, .env)
and power down, leaving ADAM + Drive + GitHub as the recovery tiers, which the
DR doc's playbooks C and D already cover.

The soak's purpose is narrow: prove BAILEY under production load (the hourly
dish schedule, the 02:00 backup with its ADAM and Drive legs, the bookmarklet,
the iPad, the cook voice loop against recipes.tbotb.com) with no behavioural
change to attribute to the engine. Watch the drill's four lessons plus the
fifth: FTS and vec tables rebuild on first start only from the dump path; a
`.db` copy carries them.

---

## 6. Convert: recipes.db → PostgreSQL 18 on BAILEY (after the soak)

The ETL is built and verified at 1,536 dimensions (749,486 rows, 61 tables,
0 mismatches, 52 s on a scratch PG 17). What remains is the sequence, on
BAILEY, with BCC still serving from SQLite throughout until the last step:

1. **Bootstrap** (§2) → `bcc`, `bcc_test`, role, extensions. Curator runs it
   with the superuser credentials; nothing stored.
2. **Dependencies.** **▶ ON BAILEY** `pip install "psycopg[binary]"` (and
   `pgvector` the Python helper is not required — pgmigrate speaks the text
   form).
3. **Full ETL into `bcc_test` first**, from a frozen copy of BAILEY's own
   recipes.db (take the 02:00 set from ADAM, never the live file):
   **▶ ON BAILEY**
   ```
   python -m pgmigrate plan --sqlite \\Adam\tbotb\Backups\recipes-db\recipes_<ts>.db --ddl pg-ddl.sql
   python -m pgmigrate run  --sqlite ...\recipes_<ts>.db --dsn %BCC_PG_TEST_DSN% --drop
   python -m pgmigrate verify --sqlite ...\recipes_<ts>.db --dsn %BCC_PG_TEST_DSN%
   ```
   Expect "vector extension: available" (the first time it has ever said so),
   the HNSW indexes built, and the KNN top-5 overlap 5/5 on the sampled
   dishes — that is the pgvector proof the 11-09 run could not give.
4. **The app port branch** (inventory REWRITE 1–7, `DB_BACKEND` switch behind
   `input/pipeline/db.connect`): `?`→`%s`, `lastrowid`→`RETURNING`,
   `json_extract`→`#>>`, `INSERT OR REPLACE`→`ON CONFLICT`, jsonb rows arrive
   as dicts, fts5 MATCH → tsquery (`test_fts_query.py` re-pinned), bm25 tiers
   → weight classes, `temp.q_match` → CTE, PRAGMA census. Developed and tested
   against `bcc_test` on BAILEY while production keeps serving SQLite. This is
   the long pole of the whole plan; nothing in §4–§5 waits on it.
5. **Backup chain redesign** (§8) must be in place before step 6.
6. **Engine cut-over on BAILEY** (an evening): stop `BCC`, checkpoint, run the
   ETL into `bcc` with `--drop`, `verify`, flip `DB_BACKEND=postgres` in
   `.env`, start `BCC`, run the §4.4 proof plus the FTS hit-set comparison
   from the ETL doc (lemon chicken, shrimp, béchamel, kenji, banana bread,
   nytimes). recipes.db stays on disk, untouched, as the rollback: flipping
   `DB_BACKEND` back is the whole rollback for the first days, with the same
   "hand-copy anything saved since" caveat.

**`dish_keywords` moves whole (the curator, 2026-12-01).** All of its rows (411,348 on 12-01,
about 190 MB in Postgres, the largest table by rows) go across, not a dish-only subset or a
rollup. It filters nothing today (the keyword pre-screen, `keyword_prescreen_default`, is off;
no run has dropped a page with it); its one reader is the demand hint on `/dish-coverage` (and
`scripts/export_dish_chapter.py`). Only about half the rows name a dish (28% of rows, 33% of
traffic, match the library's names, queries or aliases; 48% and 53% with recipes' likely-dish
names added), but the rest are kept on purpose: a dish added later finds its demand in rows that
match nothing now, and the non-dish phrases are what the pre-screen would judge pages by if it
is turned on. For step 4: `/dish-coverage` reads the whole table into Python and builds a word
index on every request (`save_recipe_api.py`, "Keyword demand: ONE scan"); in Postgres the port
should let the database do that match instead (a `pg_trgm` or `tsvector` index on `keyword`).

**Step 4 started 2026-12-04: the hybrid port.** `input/pipeline/pg_compat.py` behind
`DB_BACKEND` (curator's choice of three: a compatibility layer for the mechanical
differences, hand-written Postgres for the semantic ones, the layer removed once Postgres
has run clean). `scripts/pg_census.py` lists what is still refused (122 of 1,752 SQL
strings, 47 files, on the first run). Found and fixed on the way: the databases had the
Windows libc locale (text sorted unlike SQLite; `bootstrap_pg.py --recreate-wrong-locale`
moves them to builtin C.UTF-8) and the ETL dropped `COLLATE NOCASE` on seven columns
including `dishes.name` (now an ICU `nocase` collation; verify checks it). Reloaded
2026-12-04 into the recreated databases: VERIFY OK on both. The sortkey check still
reports ~20,000 inversions, but 19,991 of them are one row: Postgres `unaccent` folds
`«` to `<<` and Python's NFKD keeps it, so `«stafidopsoma»…` sorts first in one and
last in the other. The rest (~15) are Turkish `ı` and Greek final `ς` (`casefold` vs
`lower`). The locale itself now agrees with SQLite; these are differences between the
two sort-key functions, to settle when the app's sort moves into SQL.

**The end state is native Postgres SQL (curator, 2026-12-04: "eventually I want high
performance native postgres sql in the app").** The translation layer is the bridge,
not the destination. Phase A (now): pg_compat translates the mechanical differences so
the app runs on Postgres and the two backends can be compared on live data. Phase B
(after the cut-over has run clean and SQLite is retired): every query is rewritten as
plain Postgres and `pg_compat.translate` is deleted. Concretely:

- `%s` placeholders written in the source, no runtime `?` rewriting and no per-statement
  translation cache.
- No SAVEPOINT per statement. Transactions are explicit (`with conn.transaction()`) and a
  failed statement aborts its transaction, as Postgres intends.
- `RETURNING id` written where the id is wanted, not appended to every INSERT.
- jsonb operators (`->>`, `@>`, `?`) with GIN indexes in place of `json_extract`, and
  `ON CONFLICT … DO UPDATE` in place of `INSERT OR REPLACE`.
- `ILIKE` only where case-insensitivity is meant; `LIKE` (and its btree index) elsewhere.
- psycopg's own row factories (`dict_row`, `namedtuple_row`) and server-side cursors for
  large reads, in place of the compat `Row` and full fetch.
- `COPY` for bulk loads and `executemany` pipelines for batches.
- Each hot query checked with `EXPLAIN (ANALYZE, BUFFERS)` and indexed for Postgres.

**Found while porting save_recipe_api.py (2026-12-04), each now handled in native code:**

- *NULL order.* SQLite sorts NULLs first ascending and last descending; Postgres the
  reverse. Every `ORDER BY x DESC` on a nullable column changes silently unless it says
  `NULLS LAST`. Native ports spell it out; `translate` does not yet.
- *Decimal.* `SUM(bigint)` is `numeric` in Postgres, which psycopg returns as Decimal
  (`Decimal / float` raised on the admin home). pg_compat now loads numeric as int or
  float, as SQLite returns.
- *Temp tables.* Search materialised its text match into `temp.q_match`. A pooled
  connection (and PgBouncer) gives no guarantee the next statement reaches the same
  session, and a temp table per search churns the catalog. On Postgres the match is a
  CTE on each statement that reads it, joined once in the page query (a per-row
  correlated lookup on the CTE was quadratic: 980 ms, now 93 ms; SQLite 580 ms).
- *JSON scans.* Reading one field from every master recipe's `data` costs ~1.1 s (each
  ~19 KB jsonb detoasted and parsed); lz4 TOAST compression saved only 10%. A stored
  generated column reads the same in 3 ms. Hot fields become real columns, computed by
  the database so they cannot drift: pgmigrate `PG_EXTRA_GENERATED` (likely_dish,
  nearest_dish, nearest_distance, so far). Dish coverage went 5.2 s to 1.5 s (SQLite
  2.2 s), suggested dishes 3.6 s to 0.28 s (SQLite 0.76 s).
- *Full-text.* FTS5 bm25 becomes `ts_rank` on the weighted `fts` column. Hit sets match
  (except stopwords: "beef with broccoli" finds 32, not 23, since Postgres drops
  "with"); relevance order differs and needs a curator look. Postgres has four weights
  for six fields, so `name:` also finds the dish and `author:` also the site.

**vector_store.py ported (2026-12-04).** The vec0 side tables dissolve: each vector is
its row's `embedding vector(1536)`, so upsert / delete / rebuild / prune have nothing to
do (the row is the index entry) and can no longer drift from it. Embeddings still go
through `embeddings.vec_to_bytes`, which now returns `db.EmbeddingBytes`: plain bytes to
SQLite, a pgvector value to pg_compat, and a `vector` column reads back as the same
float32 bytes, so the dozen writers and the `np.frombuffer` readers need no edit.
Dishes and products are searched exactly (L2, as vec0); master recipes through HNSW
(cosine order, L2 reported; vectors are unit length), with `hnsw.ef_search = 100` and
`hnsw.iterative_scan = strict_order` set on the database by pgmigrate. Measured against
sqlite-vec on the same data: same neighbours on every dish query, same sets on all 40
master queries (2 near-ties swap), master KNN 2-8 ms vs 170 ms; `dish_match.build_match`
identical on 198/200 recipes (2 differ in a distance's 4th decimal). Found on the way: 30
products' JSON (and their old vec0 rows) still carry a pre-rename class ("Meatloaf
Pans"); the `product_class` column has the current one, and Postgres filters on it.

**chapters.py ported (2026-12-04).** Native: the data-point scorer (one `UPDATE ... FROM
scored` join instead of five correlated lookups per row; the paywall CASE uses `strpos`),
the corpus backfill (`ON CONFLICT DO UPDATE` that resets the columns INSERT OR REPLACE
would have wiped, with `DISTINCT ON` keeping the last row per key, as repeated REPLACEs
did), chapter top recipes and counts on the `dish_key` / `ou_score` / `chapter` generated
columns, and the sidebar seed (`ON CONFLICT DO NOTHING`). `ensure_chapters_table` is a
no-op on Postgres (pgmigrate owns the schema). Checked on both engines: sidebar list,
details, all 25 chapters' top recipes, 12 dishes rescored, the backfill (44,161 rows), all
identical. The chapter fit read its rows in no fixed order, so the two engines' fits
differed in the 15th digit; it now orders them and all 25 fits are bit-identical. Sidebar
1.7 s to 28 ms; chapter top recipes 0.7-0.9 s to 20-400 ms (still parses each recipe's JSON).

**dishes.py ported (2026-12-04).** The dish card thumbnail pick is made in SQL on
Postgres (`DISTINCT ON (dish_key)`, same rank and id tie-break as the Python loop), which
clears the startup warning. Three more stored generated columns on master_recipes
(`master_kind`, `master_rank`, `card_image`) take the full thumbnail scan from 1.9 s to
49 ms. Identical on both engines. The comparison exposed a bug that was already there in
`recompute_competitiveness`: it grouped winners by their OWN classified chapter, so a dish
with winners in two chapters got two clout figures, the last write winning in GROUP BY
order (1,333 groups for 883 dishes), and its stray winners entered other chapters'
percentile rankings. Fixed (separate commit): each dish is ranked in `dishes.chapter`
over all its top winners, and a dish with no measured winner left is cleared instead of
keeping a stale figure. On today's data this changes clout on 295 dishes and moves the
percentile by 20+ points on 95 (e.g. Hunkar Begendi 140.0 / 95.5% -> 69.4 / 7.5%).

**dish_match.py ported (2026-12-04).** Name lookups fold case with `lower()` (SQLite's
NOCASE), the rematch sweep filters with `#>>` (a JSON null counts as absent, as in
`json_extract`). Two settings reads found the connection's file with `PRAGMA
database_list`, which Postgres refuses, and the error was swallowed: on Postgres the
off-dish distance would have silently fallen back to its 1.0 default instead of the 0.925
set on 2026-09-22, and the label-move margin likewise. `db.conn_path(conn)` (None on
Postgres, where get_setting already reads the app database) fixes both, and the same
guard covers `cuisines._ensure_columns`. Identical on both engines: coverage evidence (35
names, case variants included), off-dish (60 recipes), dry-run rematch sweeps of both
tables in both modes; Postgres reads both settings (tested with temporary values, original
row restored).

**No SQLite in the apps (curator 2026-12-04: "by the completion we should be all postgres with
no sqlite db", meaning the databases the four apps use, not every script).** DPI, F2N and MBG
are already Postgres only (scanned: no SQLite code or files; DPI's `scripts/winner_facts_pilot.py`
reads BCC's recipes.db file and will go stale at cut-over). BCC had four files, and all four now
route to `bcc` (`db.PG_FILES`) and load with `pgmigrate run`: recipes.db, page_cache.db,
training.db (`is_recipe_samples`, 140k rows, the is-recipe corpus) and media.db (page
screenshots 24k, cook-voice audio 1k). Each module stops creating its tables on a Postgres
connection (pgmigrate owns the schema); the per-request reads and writes are native.
Out of scope: `enrich/data/enrich.db` (the Enrichment API, not one of the four apps) and
`experiments/affiliate/products.db`. Loaded into `bcc_test` and `bcc` with `pgmigrate add`,
every row equal (blobs by md5, embeddings as float32). 128 of the 140k training page texts
held NUL characters, which Postgres text rejects: pgmigrate drops them on load (counted in its
log) and `capture_samples` strips them on write, since a rejected insert would silently lose
the whole batch. Behaviour identical on both engines (stats, seven label-page views, capture
and labelling, 200 screenshots, 100 voice clips, stores). Speed: the labeling queues 5-9x
faster (borderline 2.2 s -> 0.45 s), screenshot store 3.5 -> 2 ms; reads equal. The page-text
search was the one case to work on: ILIKE over 1.46 B chars took 8-14 s against SQLite's 2.5 s.
`lower(col) LIKE` is 3x cheaper than ILIKE and is served by pg_trgm indexes on lower(url /
title / content) (pgmigrate `PG_EXTRA_INDEX_SQL`, ~290 MB): a specific word now 0.2-1.2 s,
but a word on half the pages ("chicken", 79k of 140k) still reads them all, 4-9 s. Tried and
rejected: lz4 TOAST and uncompressed EXTERNAL storage (no gain), more parallel workers (little).

**page_cache.db moves into Postgres (curator 2026-12-04).** The raw-page cache (paid
fetches), the YouTube transcripts and the caption pace row now live in `bcc` beside the recipes:
`db.PG_FILES` routes a `page_cache.db` path to Postgres, `pgmigrate run` loads it (`--also`), and
`pgmigrate add --sqlite page_cache.db` brought it into the live `bcc` and `bcc_test` (8,079 rows,
every row equal, blobs by md5). One engine, and the nightly dump now protects paid fetches the
file backups never carried. Identical behaviour on both engines (reads of 300 cached pages,
store, hit count kept on re-fetch, purge, transcripts, pacing). Speed: one read at a time is the
same (3.4 vs 3.6 ms, gzip and Python dominate); eight workers at once finish 1.6x faster (600
reads 1.12 s vs 1.84 s), because SQLite let one writer at a time record the hit counts. The purge
job deletes and reports the table size; autovacuum makes the space reusable, no VACUUM FULL.

**Indexes and server tuning (curator asked, 2026-12-04: "do we have optimized indexes on
the postgres tables").** Not yet. The 204 indexes are SQLite's, carried one for one, plus
GIN (fts), HNSW (vectors) and the generated-column ones. Audit: no exact duplicates, no
prefix-redundant ones; five JSON expression indexes duplicate generated columns and go
when their queries are native. The Postgres-specific pass, before the cut-over:

1. Enable `pg_stat_statements` (server `shared_preload_libraries`, a restart, superuser)
   and run BCC against bcc_test, so indexes are chosen from measured statements and
   `pg_stat_user_indexes` shows the unused ones. dish_keywords (413k rows) was the
   largest sequential reader in today's tests.
2. `LIKE` stays `LIKE` where the column is already lower-case (`url_normalized`): with
   the C collation a btree serves a prefix `LIKE`, never an `ILIKE`. Substring and
   case-insensitive matches get pg_trgm GIN indexes.
3. Server settings are stock: shared_buffers 128 MB, random_page_cost 4 (spinning-disk
   default), work_mem 4 MB. On BAILEY's SSD and RAM these want raising, but the
   server is shared with f2n, DPI and mbg, so it is one decision for all four apps.
   DRAFTED 2026-12-04: `scripts/pg_server_settings.sql` (shared_buffers 2 GB,
   effective_cache_size 8 GB, work_mem 16 MB, maintenance_work_mem 512 MB,
   random_page_cost 1.1, max_wal_size 4 GB, lz4 WAL, pg_stat_statements, slow-query
   log at 500 ms, a 5-minute idle-in-transaction limit on the bcc role only), with
   `pg_server_settings_rollback.sql`. Both tested on a scratch PG 18 cluster. Needs the
   superuser and one Postgres restart; DPI, F2N and MBG reconnect by themselves
   (pool_pre_ping), and BCC's pool now checks connections the same way.

 (the census list) are
written as native Postgres from the start, not as more translation rules. Each sits in
the `db.backend() == "postgres"` branch until SQLite goes, when the SQLite branch is
deleted. `scripts/pg_census.py` can later be turned round to list the statements still
going through `translate`, which is the Phase B worklist.

**Connections at scale (curator, 2026-12-04: "potentially thousands of concurrent
users").** Pooling is psycopg_pool, not hand-written. Each BCC process (the server, every
job) owns a pool of `BCC_PG_POOL_MAX` (default 10); a connection is held only inside a
transaction, so a request waiting on a fetch or an LLM call holds none. The ceiling is the
server's `max_connections` (PostgreSQL default 100) shared with f2n, mbg and DPI: the sum
of every process's pool maximum, plus the other apps', must stay under it. Before the
cut-over: read `SHOW max_connections` and each app's pool size, and set BCC's so a full
complement of jobs (the parallel-job cap) cannot exhaust it. When BCC runs as more than
one server process, put PgBouncer (transaction pooling) in front of Postgres; the
pool-per-process design does not preclude it, as long as no code relies on session state
(temp tables, `SET` without `LOCAL`, advisory locks held across transactions).

---

## 7. Embeddings: text-embedding-3-small → text-embedding-3-large (3,072 d)

**When.** As the last stage of §6, after the app serves from Postgres at
1,536 d and the KNN check has passed. Not during the move (§4) and not during
the SQLite soak (§5): the vec0 tables are declared `float[1536]` and the whole
SQLite path (`vector_store.py`, `check_embeddings.py`, the three vec0 DDLs)
would have to be rewritten for a dimension it is about to stop using. Doing
the re-embed once, in Postgres, against a working `<=>` KNN, is the only order
that lets each change be checked on its own.

**Storage and index.** `embedding vector(3072)` on the base table (pgvector
stores up to 16,000 d) and, because pgvector's HNSW/IVFFlat index types stop
at 2,000 d for `vector`, the index goes on a half-precision expression:

```
CREATE INDEX master_recipes_embedding_hnsw
  ON master_recipes USING hnsw ((embedding::halfvec(3072)) halfvec_cosine_ops);
-- queries must use the same expression to hit it:
ORDER BY (embedding::halfvec(3072)) <=> ($1::vector(3072))::halfvec(3072)
```
pgmigrate changes: `EMBED_DIM` becomes a measurement (blob length ÷ 4: 6,144 B
→ 1,536, 12,288 B → 3,072) instead of a constant; `hnsw_sql()` emits the
halfvec expression form when the dimension exceeds 2,000; `verify.py`'s KNN
uses the same expression. Row cost: 12,288 B per vector, so recipes.db's
15,713 vectors are ~190 MB of vectors plus the halfvec index (~100 MB); the
SQLite-side BLOBs would double to 12 KB per row if they were ever kept, which
is one more reason not to re-embed before Postgres.

**Which surfaces, in one pass, in this order** (all through the one
chokepoint `input/pipeline/embeddings.embed_text`, the only
`embeddings.create` call in runtime code; `EMBED_MODEL`/`EMBED_DIM` change
there, in `vector_store.py`, in `check_embeddings.py` and in pgmigrate):

| surface | rows | embed text | tokens/row (≈) |
|---|---|---|---|
| dishes | 525 | `compose_identity_text(identity_card)` | 60 |
| master_recipes | 14,239 (all have `_identity`) | same composer, recipe side | 62 |
| recipes | 487 (484 embedded today) | same | 62 |
| products | 396 | catalog composer | ~40 |
| product_classes | 347 | `embedding_text` column | ~35 |
| ws_categories | 217 | headline + description + products sample | ~150 |

`scripts/reembed_identity.py --force` is already the one-pass tool for the
first three (resumable by text hash; stamps model + hash + timestamp per row);
`--products` covers products; the class and ws tables need the same `--force`
path added. The composer is unchanged: identity-card `likelyDish` first, then
cuisine/ethnicity, primaries ranked by `INGREDIENT_ROLES` position and
normalised through `ingredients_lib`, then technique; **title stays OUT**
(2026-06-11 measurement: including it doubled intra-dish spread). Only the
model id and the dimension move.

**Cost and time.** ≈ 1.0 M tokens for all of recipes.db at $0.13 / M tokens
for 3-large ≈ **$0.13**. Wall time is call-bound, not token-bound:
`embed_text` sends one text per request, which the re-embed script measured at
10–25 min per 4.8k rows, so 15.7k rows is 35–80 min as-is; batching 100 texts
per request (the API takes up to 2,048) brings it under five minutes and is a
ten-line change worth making first.

**training.db — explicit decision (§9.c): do NOT re-embed in this move.**
`is_recipe_samples` holds 101,510 rows; 6,932 carry a 3-small vector (stamped
`embedding_model`), 94,578 have none, and **no code reads them yet** — the
Tier-B "embedding + logistic head" classifier in `docs/corpus-ml-strategy.md`
is unbuilt. Re-embedding the whole corpus would be ~275 M tokens (avg 10.6k
chars of page content per row) ≈ **$36** and hours; the 6,932 alone ≈ $2.50.
The right move is to leave the column as it is (the model stamp makes the old
vectors identifiable), carry the corpus as it is (since 2026-12-04 into Postgres, not
as a file: its `embedding` column becomes vector(1536) like the others), and embed it with
3-large when Tier B is actually built — at which point it may want a different
text (page content, not identity cards) anyway.

**The thresholds are the real risk.** `DEFAULT_MATCH_THRESHOLD = 0.55` in
embeddings.py was tuned on 3-small's cosine distribution ("same-dish pairs
0.55–0.85, unrelated below 0.3"); 3-large's distribution is tighter and
higher, so the same number means something else. Every cosine floor must be
re-measured on the new vectors before the re-embedded tables go live: the dish
cohort match floor, the product-class match calibration
(`scripts/calibrate_class_match.py` exists for exactly this), and the
recommender's cut-offs. The exact-alias override (name-exact beats distance
both ways) is unaffected. Plan: re-embed into `bcc_test`, re-run the
calibration scripts and the KNN overlap against the 1,536-d answers on a
sample of 50 dishes, pick the new floors, then re-embed `bcc`.

---

## 8. Backups on BAILEY — the file chain now, the Postgres chain for §6

**During §4–§5 nothing changes in the design**, only the host: the same
`bcc_backup_scheduled.bat` runs at 02:00 on BAILEY (`backup_db.py --verify`
→ ADAM dated sets + dump replayed and row-counted; prune; robocopy mirror;
rclone → Drive `recipes-db/` + `db-latest/` + `forms-mirror/`), and
`bcc_backup_check.bat` at 06:00 judges the outcomes (A–E) and mails the
curator. BCC's times, for the collision check with DPI's nightly:

| BCC task | start | typical duration | touches |
|---|---|---|---|
| BCC Recipes DB Backup | 02:00 | 15–25 min (backup+verify ~5, ADAM copies, prune, mirror, rclone ~10) | CPU for the dump replay, `\\Adam\tbotb`, Drive upload bandwidth, (standby sync ~10 min if one exists) |
| BCC Backup Check | 06:00 | < 1 min | reads ADAM, Drive, the standby URL |
| BCC Dish Schedule | hourly at :00 | 0 – 3 h, only when dishes are due | SERP + fetch spend, LLM calls, CPU |

DPI DB Backup runs at 02:30 for ~25 min (dump + verify into dpi_test a few
minutes, the rest the Drive upload) and catches up after a missed start; DPI
Backup Check at 07:00. BCC at 02:00 finishes before or near 02:30, and the two
touch different databases and different ADAM folders, so there is no
collision — **01:30 for BCC** buys a clean margin at no cost and is what §4.6
should use if the curator agrees. The hourly dish schedule is the one to keep
an eye on because a long refresh can overlap anything.

**For §6 the chain is redesigned once, before the engine cut-over:** nightly
`pg_dump -Fc bcc` → ADAM dated set, verified by `pg_restore --clean` into
`bcc_test` and row-counted (the same shape as DPI's verify-into-dpi_test);
every app database is in `bcc` from §6 on (recipes, page cache, training corpus, media;
curator 2026-12-04), so the one dump carries all of it and no file copy remains; `backup_check.py`
gets a Postgres branch for checks A–C; Drive keeps receiving the dumps. The
SQLite standby mechanism (file copy over SFTP) ends with §6; a Postgres standby
is either a nightly `pg_restore` on the standby host or streaming replication
— that is a §9 decision, not needed for the move.

---

## 9. Open items and risks — owner and the decision the curator must make

| # | item | owner | decision for the curator |
|---|---|---|---|
| a | **SSH both ways.** BAILEY→MARLEY_SVR: MARLEY_SVR has no OpenSSH Server. MARLEY_SVR→BAILEY: works again since the cable was reseated (11-10 18:36); the three locked git objects are cleared; tonight's 02:00 run is the proof | BAILEY side: dpi-06 (done). MARLEY_SVR side: curator (Settings → Optional features → OpenSSH Server, then BAILEY's key into `administrators_authorized_keys`) | install OpenSSH Server on MARLEY_SVR now (needed for option 5.1) or only if it becomes the reverse standby |
| b | **3-large is new to this side.** pgmigrate builds vector(1536); no doc or code mentions 3,072. §7 is the first write-up | BCC session | approve the §7 order (re-embed last, in Postgres) and the batching change |
| c | **training.db** | BCC session | DECIDED 2026-12-04: moves into Postgres with the rest; still do not re-embed now (§7) |
| d | **Thresholds** tuned on 3-small (0.55 dish floor, class calibration, recommender) | BCC session | approve re-calibration in `bcc_test` before the re-embedded tables serve |
| e | **What MARLEY_SVR becomes** after the week | curator | reverse standby (needs OpenSSH + a `marley:` remote) or decommission (10-29 list, power down) |
| f | **Autologon on BAILEY** — Interactive tasks + headed Playwright want a desktop; BAILEY also serves three other apps, all as services needing no session (it rebooted 18:13 today and came up serving with nobody logged on). dpi-06's view: non-interactive tasks, human-attended headed captures | curator | non-interactive tasks (recommended, matches the host's other apps) vs. autologon + lock-after-logon |
| g | **Port 8009 on BAILEY is BCC's own** standby service — CONFIRMED by dpi-06; f2n 8765, mbg 8766, dpi 8767 | — | none |
| h | **BCC's own PostgreSQL database + role + bootstrap script** (§2) | BCC session writes `scripts/bootstrap_pg.py`; curator runs it | own bootstrap (recommended) vs. a shared one |
| i | **MARLEY_SVR's six unexplained reboots** (11-09) — the ETL and any long batch run on BAILEY, never on MARLEY_SVR | curator (household, Logitech receiver, HP leftovers) | none for the move; it is a reason to move sooner |
| j | **`bcc_backup_scheduled.bat` on BAILEY must not sync to `bailey:`** (itself) | BCC session edits the bat before step 4.6 | which host is the next standby, if any |
| k | **The `bestcooksclub` tunnel** and bailey.tbotb.com after the flip | curator | keep as the staging door for the next standby, or delete; bestcooks.club itself stays a separate, parked decision |
| l | **Backup window overlap with "DPI DB Backup"** (§8) | dpi-06 reports DPI's window | move BCC's 02:00 if they collide |
| m | **Secrets off-repo**: Drive client JSON → password manager (owed since 10-29); `.env` copy verified at the freeze | curator | — |
| n | **DR doc §7 and the memory rule** "restart = service + host + script" name MARLEY; after the flip "restart BCC" means BAILEY | BCC session, after the flip | — |
| o | **Two `gdrive` remotes, one name.** BAILEY's `[gdrive]` is DPI's, on the retiring shared client_id; BCC's bat names `gdrive` by string | curator | DPI adopts BCC's own OAuth client under the one `[gdrive]` (recommended: one Drive account, one client, retirement solved for both), or BCC gets `gdrive-bcc` and the bat's remote name becomes a variable |
| p | **A service restarts on whatever is in its working tree.** f2n broke on today's 18:13 reboot because uncommitted work (migration 0049) loaded against its 0048 database | BCC session: before every restart on BAILEY the forms tree is on a committed revision; the state-log rule "commit before restart" | — |
| q | **ADAM credential on BAILEY** rides on the session login (no cmdkey entry); a task with john logged off may fail silently | curator: `cmdkey /add:Adam /user:… /pass:…` as john, then the logged-off test run in §4.6 | — |
| r | **BCC's backup at 01:30 instead of 02:00** for margin ahead of DPI's 02:30 | curator | 01:30 (recommended) or keep 02:00 |
| s | **`/dish-coverage` reads all of `dish_keywords` on every page load** (2026-12-01): a full scan of ~412k rows into Python plus an in-memory word index rebuilt per request, about 0.9 s on BAILEY (the table's B-tree indexes on `keyword`/`traffic` cannot answer a substring match). Fine on SQLite; in the port (§6 step 4) a `pg_trgm` GIN index on `keyword` lets Postgres do the match (`keyword ILIKE '%name%'` per uncovered name, or one join) and the Python index goes. All rows move (§6 note) | BCC session, in the §6 step-4 port | none (decided: keep all rows, index in Postgres) |

---

## 10. Order of work, as a list

1. Tonight: confirm the 02:00 sync to BAILEY is green (a).
2. Offline, no box changes: write `scripts/bootstrap_pg.py` (h); batch
   `embed_text` (§7); edit the bat's standby line for BAILEY (j); add psycopg
   to requirements-frozen.txt.
3. Curator decides e, f, o, q, r (g and l are settled: 8009 is BCC's, DPI's
   window is 02:30; BAILEY-side review by dpi-06 received 11-10 19:15, order
   and landing zone agreed).
4. Cut-over day (§4) → one-week soak (§5).
5. Bootstrap on BAILEY (§2) → ETL into `bcc_test` with pgvector (§6.3) → app
   port branch (§6.4) → backup chain (§8) → engine cut-over (§6.6).
6. Re-embed to 3-large in `bcc_test`, re-calibrate (d), then `bcc` (§7).
7. Paper: DR doc §7, playbook, memory rule, state log (n).

---

## 11. Update 2026-11-29: decisions taken, what changed since the draft, and the sheet for the day

The curator asked on 2026-11-29 to proceed with the move, staying on SQLite ("we'd leave
the dbms as sqlite for now"). Sections 6 and 7 (PostgreSQL, the larger embeddings) are
not part of this move.

### Decisions (curator, 2026-11-29)

| Item | Decision |
|---|---|
| When | **Prepare now, flip later.** The flip waits until the new nightly backup has run cleanly on its own at least once. |
| e. MARLEY after the week | **Reverse standby.** Needs OpenSSH Server on MARLEY (the curator installs it) and a `marley:` remote on BAILEY. |
| f. Scheduled jobs on BAILEY | **Run without anyone logged in.** No auto-login. Captures needing a visible browser need the curator logged in at BAILEY. |
| o. Google Drive login | **One login for both apps**: DPI moves onto BCC's own Google sign-in under the one `[gdrive]`. This touches DPI's backup, so it is done in a DPI session on BAILEY, not from here. |
| r. Backup time | 01:30, clear of DPI's 02:30 (the plan's recommendation; not separately confirmed). |

### What changed since the 11-10 draft

- **Never start from the nightly file.** Step 4.2 and 4.3 assumed the newest file on the
  network drive was good. On 11-28 and 11-29 it was a torn copy of the live database, and
  BAILEY was loaded from it. Since commit 456abf6 the backup snapshots with SQLite's online
  backup, proves each copy identical by checksum and writes `<file>.verified`; the mirror
  loads only a verified copy and stops if there is none. Step 4.4 gains a line: run
  `PRAGMA integrity_check` on BAILEY's `recipes.db` before the tunnel is flipped.
- **The search kit** (`searchkit`, created 11-21) is now on GitHub (private), cloned on
  BAILEY, installed into BCC's Python there, and owned by BAILEY like the other kits.
- **The backup-drive password is not stored on BAILEY.** Checked over SSH: `\Adam\tbotb`
  is not reachable from a non-interactive session there and `cmdkey /list` has no entry.
  Item q is therefore required, not optional: without it the nightly backup on BAILEY fails.
- **Parallel dish refreshes:** start at four at once on BAILEY (13.6 GB free of 32 GB with
  f2n, mbg, DPI and PostgreSQL running), not MARLEY's six, and measure.
- **The page cache** (`page_cache.db`, 491 MB) is not on BAILEY; carry it on the day. From
  the Postgres cut-over it is not a file at all: `python -m pgmigrate run` loads it into `bcc`
  with recipes.db (`--also`, default `page_cache.db`), so run it where the newest copy is.
- **In-app alerts:** a failed backup now shows as a red marker on every admin page. After
  the flip the 06:00 check runs on BAILEY and writes to BAILEY's database, so the marker
  follows the live machine with no change.
- **"Restart BCC"** means `bcc_restart.bat` on BAILEY from the flip onward (item n).

### The sheet for the day

Who does each step: **C** = the curator at the keyboard (needs an admin prompt, a password
or a token), **A** = the assistant over SSH.

| # | Step | Who |
|---|---|---|
| 1 | Confirm nothing is running: no jobs on MARLEY, last night's backup verified, no alert marker showing. | A |
| 2 | Store the backup-drive password on BAILEY, logged in as john: `cmdkey /add:Adam /user:<user> /pass:<password>`. | C |
| 3 | Freeze MARLEY: disable its three BCC tasks, stop the BCC service and set it Disabled (elevated). | C |
| 4 | Final verified backup on MARLEY: `python backup_db.py --verify --dest \Adam\tbotb\Backups\recipes-db`; wait for RESTORE OK. | A |
| 5 | Final mirror to BAILEY with databases: `.\bcc_sync_standby.ps1 -Standby BAILEY -WithDbs`; then copy `page_cache.db`, `generated\` and `input\` once more. | A |
| 6 | Compare: integrity check on BAILEY's `recipes.db`; row counts equal on both machines; the §4.4 proof list on BAILEY. | A |
| 7 | Edit `bcc_backup_scheduled.bat` on BAILEY so it no longer mirrors to `bailey:` (itself). | A |
| 8 | Flip the tunnel: stop and disable Cloudflared on MARLEY; on BAILEY reinstall it with the `recipes` tunnel token from Cloudflare (Zero Trust, Networks, Tunnels, recipes, Configure). Elevated on both. | C |
| 9 | Confirm `https://recipes.tbotb.com` is served by BAILEY, by content and process id, not by a 200 alone. | A |
| 10 | Create the three BCC tasks on BAILEY to run whether or not john is logged in (needs john's password once): backup 01:30, check 06:00, dish schedule hourly. Delete `BCC-Drill`. | C |
| 11 | Run the backup task once by hand with john logged off; read `backup.log` for RESTORE OK, the network-drive copies and the cloud step. | C then A |
| 12 | Set the parallel cap to four; run one dish refresh by name. | A |
| 13 | Next morning: no alert marker, the hourly schedule ran. Then the paperwork: disaster-recovery notes, memory rule, state log. | A |

Rollback during the first day or two: stop Cloudflared on BAILEY, start it and BCC on MARLEY,
re-enable MARLEY's tasks, and copy back by hand anything saved on BAILEY in between.
**Superseded (12-02):** the flip moved the hostnames onto BAILEY's shared `bestcooksclub`
tunnel instead of step 8's reinstall, so stopping Cloudflared on BAILEY would also take
down f2n, mbg and DPI. Fail over per `docs/disaster-recovery.md` §7.

Separate from the day, in a DPI session on BAILEY: move DPI's backup onto the shared Google
sign-in. Until then BCC's off-site copy from BAILEY has no working remote of its own, so
step 11's cloud line will fail unless this is done first.

---
## 12. Update 2026-12-04: the engine cut-over, ready to run

**Decision (curator, 2026-12-04): cut over now, before more is built on SQLite.** The
side-table move of the three bulky JSON fields (`_measurements` 64 MB, `review` 43 MB,
`_extract_trace` 12 MB of master_recipes' 299 MB) waits until after it, so it is written
once, for Postgres only. Its survey: every writer rewrites the whole `data` document (no
`json_set` in app code), so a split on write plus an attach on read is clean; the readers
that need the fields are the recipe form (`GET /recipes/{id}`), cook rework (`_load`) and
book reviews (`recipes_for_dish`); the claim path copies a document to a new row and must
carry the extras.

**Backups on Postgres (§8, built).** `backup_db.py` takes the Postgres path when
`DB_BACKEND=postgres` (`pg_backup.py`): one `pg_dump -Fc --schema public` of `bcc` (every
app database, 81 tables, 1.17 M rows, 2.58 GB, ~3.5 min), row counts from the same
exported snapshot, **restored into bcc_test and every count compared** (~6 min), then
copied to ADAM, proved byte-identical, `bcc_<stamp>.dump.verified` and `.counts.json`
written. Retention (`prune_backups.py`, kind `bcc`) is the recipes policy; the nightly bat
sends `bcc_*.dump` to Drive (4.7 TB free); `backup_check.py` judges the dump (fresh,
restore-verified, not shrunken) and its counts when DB_BACKEND=postgres. The first trial
restore found two faults, both fixed: a restore runs with an empty search_path, so BCC's
SQL functions name their helpers with the schema (`public.bcc_to_num`), and
`pg_stat_statements` moved from `public` to `extensions` so the restore can empty `public`.
The nightly is now longer (dump, restore check, Drive, standby restore): the backup task's
time limit must allow ~3 hours (elevated: `Set-ScheduledTask`, ExecutionTimeLimit PT3H).

**The standby (MARLEY_SVR) runs PostgreSQL 18.** PG 17 removed (its data folder kept at
`C:\PG17-data-retired-2026-12-04`). The EDB installer will not run over SSH (exit 1, no
readable log), so MARLEY got BAILEY's own PG 18.0 `bin`/`lib`/`share` (pgvector 0.8.7
included, same build), `initdb` (UTF8, English_United States.1252, scram-sha-256, as
BAILEY), service `postgresql-x64-18` as NetworkService on 5432, the same superuser
password as BAILEY, and `scripts/bootstrap_pg.py` (role bcc, bcc + bcc_test, extensions).
`bcc_sync_standby.ps1 -WithDbs` on Postgres pushes the newest VERIFIED dump and runs
`backup_db.py --restore-standby DUMP --confirm-host MARLEY_SVR` there (refuses on any other
host; re-checks every table's count against the dump's counts.json). A Postgres dump
restores across machines; the old file copy did not need to.

**Connections.** Job processes pool 4 connections (`jobs/__main__.py`), the server 10:
BCC's worst case 34; with DPI 30, F2N 45, MBG 45 the four apps could open 154.
`max_connections = 200` is staged (`ALTER SYSTEM`) and applies at the cut-over's
PostgreSQL restart.

**Pre-flight checks run 2026-12-04.** The card/author/channel columns: 31 endpoint
outputs identical HEAD vs new code. A sweep of every parameter-free GET route (97) on
SQLite vs Postgres: one failure, `/cuisines` (`SUM(confirmed = 0)`: Postgres has no
sum(boolean)); that and two more boolean sums (search usage, dish classes) rewritten as
`SUM(CASE ...)`. Census: the only app-code refusals left are the four in the SQLite backup
code, which Postgres mode no longer runs.

**The cut-over is one script: `bcc_cutover.bat`** (asks for administrator rights; log in
`cutover.log`): preflight (PostgreSQL up, no job running) → pause every enabled `BCC*`
task → stop BCC → a last verified SQLite backup to ADAM (the rollback point) →
`pgmigrate run --drop` (all four files) with its verify → restart PostgreSQL → `.env`
DB_BACKEND=postgres (old file kept as `.env.pre-cutover`) → start BCC and compare the
master count it serves with Postgres' → re-enable the tasks. Any failure before the switch
puts BCC back on SQLite; if BCC does not answer after it, the script restores `.env` and
restarts on SQLite. Rollback later: DB_BACKEND=sqlite + bcc_restart.bat (hand-copy anything
saved since).
