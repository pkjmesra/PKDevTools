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
