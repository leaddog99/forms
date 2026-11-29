"""The in-app alert list (input/pipeline/alerts.py) and the backup's snapshot rule (backup_db.py)."""
import sqlite3
from pathlib import Path

import pytest

import backup_db
from input.pipeline import alerts


@pytest.fixture
def adb(tmp_path, monkeypatch):
    path = tmp_path / "alerts.db"

    def conn():
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE IF NOT EXISTS system_alerts (key TEXT PRIMARY KEY, level TEXT NOT NULL DEFAULT 'problem', "
                  "title TEXT NOT NULL, body TEXT, raised_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
                  "seen_count INTEGER NOT NULL DEFAULT 1, cleared_at TEXT, dismissed_at TEXT, dismissed_by TEXT)")
        return c
    monkeypatch.setattr(alerts, "_alerts_conn", conn)
    return path


def test_a_problem_stays_open_until_cleared_and_counts_each_sighting(adb):
    alerts.raise_alert("backup", "Backup failed", "detail")
    alerts.raise_alert("backup", "Backup failed", "detail 2")
    (a,) = alerts.open_alerts()
    assert a["title"] == "Backup failed" and a["seen_count"] == 2 and a["body"] == "detail 2"
    alerts.clear_alert("backup")
    assert alerts.open_alerts() == []
    alerts.raise_alert("backup", "Backup failed again")
    assert alerts.open_alerts()[0]["seen_count"] == 1          # a new episode, not the old one continued


def test_a_hidden_problem_comes_back_only_when_its_wording_changes(adb):
    alerts.raise_alert("backup", "Backup failed")
    assert alerts.dismiss_alert("backup", "john") is True
    assert alerts.open_alerts() == [] and len(alerts.open_alerts(include_dismissed=True)) == 1
    alerts.raise_alert("backup", "Backup failed")              # same problem, found again: stays hidden
    assert alerts.open_alerts() == []
    alerts.raise_alert("backup", "Backup failed: no good copy in a week")
    assert [a["title"] for a in alerts.open_alerts()] == ["Backup failed: no good copy in a week"]
    assert alerts.dismiss_alert("nothing") is False


def test_snapshot_is_a_checked_consistent_copy_and_the_copy_is_proved_identical(tmp_path, monkeypatch):
    monkeypatch.setattr(backup_db, "SNAP_DIR", tmp_path / "snaps")
    live = tmp_path / "live.db"
    c = sqlite3.connect(live)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE t (x)")
    c.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(500)])
    c.commit()
    c.execute("INSERT INTO t VALUES (-1)")                    # an open, uncommitted write while we snapshot
    snap = backup_db.snapshot(live, "s.db")
    assert sqlite3.connect(snap).execute("SELECT COUNT(*) FROM t").fetchone()[0] == 500
    dst = tmp_path / "out" / "recipes_x.db"
    dst.parent.mkdir()
    digest = backup_db.copy_verified(snap, dst)
    assert digest == backup_db.sha256_of(dst) and digest in Path(str(dst) + ".verified").read_text()
    c.close()


def test_a_damaged_source_never_becomes_a_backup(tmp_path, monkeypatch):
    monkeypatch.setattr(backup_db, "SNAP_DIR", tmp_path / "snaps")
    monkeypatch.setattr(backup_db.time, "sleep", lambda s: None)
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"SQLite format 3\x00" + b"\x00" * 4096)
    with pytest.raises(RuntimeError, match="no sound snapshot"):
        backup_db.snapshot(bad, "b.db", tries=2)
