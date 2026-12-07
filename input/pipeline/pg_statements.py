"""Postgres statement history, kept for the native-SQL review (Phase B).

pg_stat_statements (installed in the bcc database) already counts every
statement the app runs: calls, time, rows, cache hits. Its counters are
cumulative and reset when Postgres restarts, so on its own it cannot show a
fortnight's history. `snapshot()` copies the app's own statements into
`pg_statement_snapshots` once a day (scheduled job `pg_statement_snapshot`);
`report()` reads the deltas between snapshots, so a restart in the middle
costs one day's counts instead of the history.

What the review is FOR: statements written for SQLite, where the cheap thing
was a round trip per row and JSON lived as text, often have a better
Postgres-native form (set-based UPDATE ... FROM VALUES, jsonb operators in SQL
instead of loading `data` into Python, LATERAL KNN in one statement, generated
columns or triggers instead of whole-table recomputes). Findings are recorded
in docs/postgres-optimization-log.md; this module only gathers the evidence.

CLI:
    python -m input.pipeline.pg_statements snapshot
    python -m input.pipeline.pg_statements report [--days 14] [--top 30] [--by time|calls]
"""
from __future__ import annotations

import argparse
import re
from datetime import datetime, timezone

from input.pipeline import db as db_lib

# Not the app's statements: the migration, backups (pg_dump COPY), schema
# changes, transaction control, and this module's own reads.
_NOISE = re.compile(
    r"^\s*(COPY|CREATE|ALTER|DROP|VACUUM|ANALYZE|REINDEX|CLUSTER|SET|SHOW|RESET|BEGIN|"
    r"START|COMMIT|ROLLBACK|SAVEPOINT|RELEASE|TRUNCATE|LOCK|DISCARD|DEALLOCATE)\b", re.I)


def _native(sql: str):
    from input.pipeline.pg_compat import Native
    return Native(sql)


def ensure_table(conn) -> None:
    conn.execute(_native("""
        CREATE TABLE IF NOT EXISTS pg_statement_snapshots (
            taken_at        timestamptz NOT NULL,
            stats_reset     timestamptz,
            queryid         bigint NOT NULL,
            query           text NOT NULL,
            calls           bigint NOT NULL,
            total_exec_ms   double precision NOT NULL,
            rows            bigint NOT NULL,
            blks_hit        bigint NOT NULL,
            blks_read       bigint NOT NULL,
            temp_blks       bigint NOT NULL,
            PRIMARY KEY (taken_at, queryid)
        )"""))
    conn.execute(_native(
        "CREATE INDEX IF NOT EXISTS pg_statement_snapshots_qid "
        "ON pg_statement_snapshots (queryid, taken_at)"))
    conn.commit()


def snapshot(conn) -> dict:
    """Copy the current cumulative counters for this role's statements."""
    if not db_lib.is_pg():
        return {"skipped": "not on Postgres"}
    ensure_table(conn)
    now = datetime.now(timezone.utc)
    reset = conn.execute(_native("SELECT stats_reset FROM pg_stat_statements_info")).fetchone()
    rows = conn.execute(_native("""
        SELECT queryid, query, sum(calls), sum(total_exec_time), sum(rows),
               sum(shared_blks_hit), sum(shared_blks_read),
               sum(temp_blks_read + temp_blks_written)
          FROM pg_stat_statements
         WHERE userid = (SELECT oid FROM pg_roles WHERE rolname = current_user)
           AND dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
           AND queryid IS NOT NULL
         GROUP BY queryid, query""")).fetchall()
    kept = [r for r in rows if not _NOISE.match(r[1] or "")
            and "pg_stat_statements" not in (r[1] or "")]
    with conn:
        for qid, q, calls, tot, nrows, hit, read, temp in kept:
            conn.execute(_native("""
                INSERT INTO pg_statement_snapshots (taken_at, stats_reset, queryid, query,
                    calls, total_exec_ms, rows, blks_hit, blks_read, temp_blks)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT DO NOTHING"""),
                (now, reset[0] if reset else None, qid, q, calls, tot, nrows, hit, read, temp))
    return {"taken_at": now.isoformat(), "statements": len(kept), "skipped_noise": len(rows) - len(kept)}


def report(conn, days: float = 14, top: int = 30, by: str = "time") -> list[dict]:
    """Per statement over the window: calls, total/mean ms, rows per call, % of
    pages read from disk. Deltas are taken between consecutive snapshots; a
    counter that went DOWN means Postgres restarted, and the later value is
    counted whole (what accrued since the restart)."""
    order = {"time": "total_ms", "calls": "calls", "mean": "mean_ms"}.get(by, "total_ms")
    sql = f"""
        WITH s AS (
          SELECT queryid, query, taken_at, calls, total_exec_ms, rows, blks_hit, blks_read,
                 lag(calls)         OVER w AS p_calls,
                 lag(total_exec_ms) OVER w AS p_ms,
                 lag(rows)          OVER w AS p_rows,
                 lag(blks_hit)      OVER w AS p_hit,
                 lag(blks_read)     OVER w AS p_read
            FROM pg_statement_snapshots
           WHERE taken_at >= now() - make_interval(days => %s)
          WINDOW w AS (PARTITION BY queryid ORDER BY taken_at)
        ), d AS (
          SELECT queryid, max(query) AS query,
                 sum(CASE WHEN p_calls IS NULL OR calls < p_calls THEN calls ELSE calls - p_calls END) AS calls,
                 sum(CASE WHEN p_calls IS NULL OR calls < p_calls THEN total_exec_ms ELSE total_exec_ms - p_ms END) AS total_ms,
                 sum(CASE WHEN p_calls IS NULL OR calls < p_calls THEN rows ELSE rows - p_rows END) AS rows,
                 sum(CASE WHEN p_calls IS NULL OR calls < p_calls THEN blks_hit ELSE blks_hit - p_hit END) AS hit,
                 sum(CASE WHEN p_calls IS NULL OR calls < p_calls THEN blks_read ELSE blks_read - p_read END) AS read
            FROM s GROUP BY queryid
        )
        SELECT queryid, query, calls, total_ms, total_ms / greatest(calls, 1) AS mean_ms,
               rows::numeric / greatest(calls, 1) AS rows_per_call,
               100.0 * read / greatest(hit + read, 1) AS pct_disk
          FROM d WHERE calls > 0
         ORDER BY {order} DESC LIMIT %s"""
    out = []
    for qid, q, calls, tot, mean, rpc, disk in conn.execute(_native(sql), (days, top)).fetchall():
        out.append({"queryid": qid, "query": " ".join((q or "").split()), "calls": int(calls),
                    "total_s": round(float(tot) / 1000, 1), "mean_ms": round(float(mean), 2),
                    "rows_per_call": round(float(rpc), 1), "pct_disk": round(float(disk), 1)})
    return out


def _main() -> None:
    from dotenv import load_dotenv
    load_dotenv()
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("snapshot")
    r = sub.add_parser("report")
    r.add_argument("--days", type=float, default=14)
    r.add_argument("--top", type=int, default=30)
    r.add_argument("--by", choices=("time", "calls", "mean"), default="time")
    a = ap.parse_args()
    conn = db_lib.connect(db_lib.DEFAULT_DB)
    if a.cmd == "snapshot":
        print(snapshot(conn))
    else:
        for i, row in enumerate(report(conn, a.days, a.top, a.by), 1):
            print(f"{i:>3}. {row['calls']:>8} calls  {row['total_s']:>8}s  {row['mean_ms']:>9}ms/call  "
                  f"{row['rows_per_call']:>8} rows/call  {row['pct_disk']:>5}% disk  [{row['queryid']}]")
            print(f"       {row['query'][:220]}")


if __name__ == "__main__":
    _main()
