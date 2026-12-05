-- Undo scripts/pg_server_settings.sql: back to the stock settings in postgresql.conf.
--   & "C:\Program Files\PostgreSQL\18\bin\psql.exe" -U postgres -d postgres -f scripts\pg_server_settings_rollback.sql
--   Restart-Service postgresql-x64-18
-- (pg_stat_statements can stay installed in bcc / bcc_test: unused, it costs nothing.)
ALTER SYSTEM RESET shared_buffers;
ALTER SYSTEM RESET effective_cache_size;
ALTER SYSTEM RESET work_mem;
ALTER SYSTEM RESET maintenance_work_mem;
ALTER SYSTEM RESET autovacuum_work_mem;
ALTER SYSTEM RESET random_page_cost;
ALTER SYSTEM RESET max_wal_size;
ALTER SYSTEM RESET min_wal_size;
ALTER SYSTEM RESET wal_compression;
ALTER SYSTEM RESET shared_preload_libraries;
ALTER SYSTEM RESET track_io_timing;
ALTER SYSTEM RESET log_min_duration_statement;
ALTER SYSTEM RESET log_lock_waits;
ALTER SYSTEM RESET log_autovacuum_min_duration;
ALTER ROLE bcc RESET idle_in_transaction_session_timeout;
SELECT pg_reload_conf();
ALTER SYSTEM RESET max_connections;   -- back to 100 at the next restart
