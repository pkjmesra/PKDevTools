"""Network-free tests for PK_DB_PROVIDER=auto (Turso probe and guarded failover)."""
import os
from unittest.mock import patch

import pytest

from PKDevTools.classes.DBManager import DBManager


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(DBManager, "_autoProvider", None)
    monkeypatch.setattr(DBManager, "failoverActive", False)
    monkeypatch.setenv("PK_DB_PROVIDER", "auto")


def test_auto_stays_on_turso_when_reachable():
    with patch.object(DBManager, "_tursoReachable", return_value=True):
        assert DBManager.provider() == DBManager.PROVIDER_TURSO
    assert DBManager.failoverActive is False


def test_auto_fails_over_when_turso_down_and_backup_restorable(tmp_path, monkeypatch):
    target = str(tmp_path / "pk.db")
    monkeypatch.setenv("PK_SQLITE_PATH", target)

    def fake_download(self, force=False):
        open(self.localPath, "wb").write(b"x")
        return True

    with patch.object(DBManager, "_tursoReachable", return_value=False), \
         patch("PKDevTools.classes.SqliteGitHubSync.SqliteGitHubSync.download", fake_download):
        assert DBManager.provider() == DBManager.PROVIDER_SQLITE
    assert DBManager.failoverActive is True


def test_auto_never_fails_over_to_an_empty_database(tmp_path, monkeypatch):
    monkeypatch.setenv("PK_SQLITE_PATH", str(tmp_path / "missing.db"))
    with patch.object(DBManager, "_tursoReachable", return_value=False), \
         patch("PKDevTools.classes.SqliteGitHubSync.SqliteGitHubSync.download", return_value=False):
        assert DBManager.provider() == DBManager.PROVIDER_TURSO
    assert DBManager.failoverActive is False


def test_probe_false_without_credentials(monkeypatch):
    monkeypatch.delenv("TDU", raising=False)
    monkeypatch.delenv("TAT", raising=False)
    with patch("PKDevTools.classes.DBManager.PKEnvironment") as env:
        env.return_value.allSecrets = {}
        assert DBManager._tursoReachable() is False


def test_probe_is_cached_per_process():
    with patch.object(DBManager, "_tursoReachable", return_value=True) as probe:
        DBManager.provider(); DBManager.provider()
    assert probe.call_count == 1


def test_recent_paid_keys_returns_newest_first_map(tmp_path, monkeypatch):
    import sqlite3
    db = DBManager.__new__(DBManager)
    db.sqlitePath = str(tmp_path / "k.db")
    con = sqlite3.connect(db.sqlitePath, check_same_thread=False)
    con.execute("CREATE TABLE datakeys(keyDate TEXT PRIMARY KEY, baseKey TEXT, paidKey TEXT, createdAt TEXT)")
    con.executemany("INSERT INTO datakeys VALUES (?,?,?,'')",
                    [("2026-12-30", "b1", "p1"), ("2026-12-31", "b2", "p2"), ("2027-01-01", "b3", "p3")])
    con.commit()
    db.conn = con
    db.connection = lambda: con
    db.ensureDataKeysSchema = lambda: True
    db.execute_query = lambda q, p=None, commit=False: con.execute(q, p or ())
    assert db.getRecentPaidKeys(2) == {"2027-01-01": "p3", "2026-12-31": "p2"}


def test_purge_old_alertlog_keeps_only_the_last_three_months():
    import sqlite3
    from PKDevTools.classes.DBManager import DBManager

    class _Db(DBManager):
        def __init__(self, conn):
            self.libsql_available = False
            self.url = self.token = None
            self.conn = conn

        def connection(self):
            return self.conn

    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE alertlog(id INTEGER PRIMARY KEY, runDate TEXT)")
    c.executemany("INSERT INTO alertlog(runDate) VALUES (?)",
                  [("2026-09-30",), ("2026-10-01",), ("2026-12-31",)])
    db = _Db(c)
    assert db._monthsBefore("2027-01-01", 3) == "2026-10-01"
    assert db._monthsBefore("2027-05-31", 3) == "2027-02-28"     # clamped to month end
    assert db.purgeOldAlertLog(today="2027-01-01") == 1          # only 2026-09-30 is older than the cutoff
    assert [r[0] for r in c.execute("SELECT runDate FROM alertlog ORDER BY runDate")] == ["2026-10-01", "2026-12-31"]
    c.execute("DROP TABLE alertlog")
    assert db.purgeOldAlertLog(today="2027-01-01") == 0          # missing table never raises
