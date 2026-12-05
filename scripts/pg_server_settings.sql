-- PostgreSQL 18 server settings for BAILEY (shared by BCC, DPI, F2N and MBG).
-- DRAFT 2026-12-04, docs/bcc-to-bailey-migration-plan.md §6 "Indexes and server tuning".
--
-- The machine: 31.7 GB RAM (also a desktop: Chrome, PyCharm, ~7 GB free in use),
-- i7-12700 (12 cores / 20 threads), one NVMe SSD (110 GB free). The data: bcc 1.2 GB,
-- dpi 0.7 GB, mbg 0.15 GB, f2n 0.06 GB (plus *_test copies). Every app's whole working
-- set fits in memory; the stock settings (128 MB cache, spinning-disk cost model,
-- 4 MB sort memory) were written for a much smaller, slower machine.
--
-- ALTER SYSTEM writes postgresql.auto.conf and leaves postgresql.conf untouched;
-- pg_server_settings_rollback.sql undoes every line here.
--
-- APPLY (PowerShell on BAILEY, superuser password asked once per psql):
--   & "C:\Program Files\PostgreSQL\18\bin\psql.exe" -U postgres -d postgres -f scripts\pg_server_settings.sql
--   Restart-Service postgresql-x64-18        # shared_buffers / shared_preload_libraries need it
--   & "C:\Program Files\PostgreSQL\18\bin\psql.exe" -U postgres -d bcc -c "CREATE EXTENSION IF NOT EXISTS pg_stat_statements SCHEMA extensions"
--   & "C:\Program Files\PostgreSQL\18\bin\psql.exe" -U postgres -d bcc_test -c "CREATE EXTENSION IF NOT EXISTS pg_stat_statements SCHEMA extensions"
-- The restart takes seconds. DPI, F2N and MBG use SQLAlchemy with pool_pre_ping=True,
-- so they reconnect by themselves; their in-flight requests at that instant fail once.

-- ---------------------------------------------------------------- memory (restart)
-- Postgres' own cache. 2 GB holds every production database whole, with room for
-- growth, while leaving the OS file cache and the desktop most of the RAM. Raise
-- toward 4 GB as bcc grows past ~2 GB.
ALTER SYSTEM SET shared_buffers = '2GB';

-- --------------------------------------------------------------- memory (reload)
-- A planner hint, not an allocation: how much of the data the OS is likely caching.
-- 8 GB is conservative for a desktop that keeps ~7 GB free.
ALTER SYSTEM SET effective_cache_size = '8GB';
-- Per sort / hash step of a query. 16 MB keeps facet counts and the search CTEs in
-- memory; worst case 100 connections x a few steps stays around 2-3 GB.
ALTER SYSTEM SET work_mem = '16MB';
-- Index builds (the HNSW vector index took 49 s with 64 MB) and manual VACUUM.
ALTER SYSTEM SET maintenance_work_mem = '512MB';
-- Autovacuum's own cap, so three workers cannot take 3 x 512 MB.
ALTER SYSTEM SET autovacuum_work_mem = '128MB';

-- ------------------------------------------------------------ planner (reload)
-- NVMe: a random read costs about what a sequential one does. At the default 4 the
-- planner prefers scanning a whole table over using an index it should use.
ALTER SYSTEM SET random_page_cost = 1.1;

-- --------------------------------------------------------------- WAL (reload)
-- Fewer forced checkpoints during bulk writes (ETL reloads, dish refreshes, the
-- generated-column rewrites). 4 GB of 110 GB free.
ALTER SYSTEM SET max_wal_size = '4GB';
ALTER SYSTEM SET min_wal_size = '512MB';
-- recipe rows are ~19 KB JSON; lz4 roughly halves the WAL they write, cheaply.
ALTER SYSTEM SET wal_compression = 'lz4';

-- ---------------------------------------------------- measurement (restart)
-- pg_stat_statements: every statement's calls, total time, rows and buffer reads,
-- the basis for choosing indexes from what the apps actually run (step 1 of the
-- index pass). Overhead is a few percent at most.
ALTER SYSTEM SET shared_preload_libraries = 'pg_stat_statements';
-- I/O time in EXPLAIN (ANALYZE, BUFFERS) and in pg_stat_statements.
ALTER SYSTEM SET track_io_timing = on;

-- ------------------------------------------------------------ logging (reload)
-- Any statement over 500 ms lands in the server log, with its text. Ten minutes of
-- normal traffic shows which queries matter.
ALTER SYSTEM SET log_min_duration_statement = '500ms';
-- A statement waiting longer than deadlock_timeout (1 s) for a lock is logged.
ALTER SYSTEM SET log_lock_waits = on;
-- Autovacuum runs over 10 s are logged (was 10 minutes).
ALTER SYSTEM SET log_autovacuum_min_duration = '10s';

-- ------------------------------------------------------------- BCC role only
-- A BCC transaction left open (a request that died between BEGIN and COMMIT)
-- holds row locks and a pooled connection. After 5 minutes idle, Postgres ends
-- that session. Scoped to the bcc role, so the other apps are unaffected.
ALTER ROLE bcc SET idle_in_transaction_session_timeout = '5min';

-- Connections (2026-12-04, before the BCC cut-over): the WORST case, every pool full,
-- is BCC 34 (server 10 + 6 parallel jobs x 4, jobs/__main__.py) + DPI 30 + F2N 45 +
-- MBG 45 (SQLAlchemy pool_size + max_overflow) = 154. 13 are in use on a normal day,
-- but a busy night of jobs must never meet "too many clients". ~10 MB each; 32 GB RAM.
-- Takes effect at the next server restart.
ALTER SYSTEM SET max_connections = 200;

-- Unchanged on purpose:
--   jit                     not compiled into this Windows build (pg_jit_available() = false).
--   huge_pages = try        needs the Windows "Lock pages in memory" right; not worth it at 2 GB.
--   io_method = worker,
--   effective_io_concurrency = 16   PG 18 defaults, right for Windows.
--   autovacuum scale factors        tuned per table later (master_recipes), not server-wide.

SELECT pg_reload_conf();   -- the reload-level settings take effect now; the rest at restart
SELECT pg_sleep(1);        -- let the reload land before reading the values back
-- shared_buffers and shared_preload_libraries show pending_restart = t until the restart.
SELECT name, setting, unit, pending_restart
  FROM pg_settings
 WHERE name IN ('shared_buffers', 'effective_cache_size', 'work_mem', 'maintenance_work_mem',
                'autovacuum_work_mem', 'random_page_cost', 'max_wal_size', 'min_wal_size',
                'wal_compression', 'shared_preload_libraries', 'track_io_timing',
                'log_min_duration_statement', 'log_lock_waits', 'log_autovacuum_min_duration')
 ORDER BY name;
-- Tested 2026-12-04 on a scratch PG 18 cluster: applied, restarted, every value
-- above as intended, pg_stat_statements answering; the rollback emptied
-- postgresql.auto.conf.
