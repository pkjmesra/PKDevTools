"""Every exit path of a bot must publish its SQLite data before the next run starts (offline tests)."""
import os
import signal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import PKDevTools.classes.DBManager as dbm
from PKDevTools.classes.DBManager import DBManager
from PKDevTools.classes.SqliteGitHubSync import SqliteGitHubSync


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("PK_DB_PROVIDER", raising=False)


def _fake_db_class(outcomes, created):
    """A DBManager stand-in whose instances come from ``outcomes`` (one per attempt)."""

    class Fake:
        PROVIDER_SQLITE, PROVIDER_TURSO = DBManager.PROVIDER_SQLITE, DBManager.PROVIDER_TURSO
        provider = staticmethod(lambda: DBManager.PROVIDER_SQLITE)

        def __init__(self):
            created.append(self)
            o = outcomes[min(len(created), len(outcomes)) - 1]
            if isinstance(o, Exception):
                raise o
            self.sqliteSync = MagicMock(_dirty=o["dirty"], isWriter=lambda: o.get("writer", True))
            self.writeQueue = MagicMock(_pending=o.get("pending", []))
            self.conn = object()
            self.drained = self.closed = False

        def drainWriteQueue(self):
            self.drained = True

        def close(self):
            self.closed = True

    return Fake


def test_provider_reads_the_sourced_env_file_when_the_real_env_is_empty():
    fake = SimpleNamespace(allSecrets={"PK_DB_PROVIDER": "'sqlite'"})
    with patch("PKDevTools.classes.Environment.PKEnvironment", return_value=fake):
        assert DBManager.provider() == DBManager.PROVIDER_SQLITE


def test_real_env_wins_over_the_env_file(monkeypatch):
    monkeypatch.setenv("PK_DB_PROVIDER", "turso")
    fake = SimpleNamespace(allSecrets={"PK_DB_PROVIDER": "sqlite"})
    with patch("PKDevTools.classes.Environment.PKEnvironment", return_value=fake):
        assert DBManager.provider() == DBManager.PROVIDER_TURSO


def test_publish_is_a_noop_success_when_turso_is_primary(monkeypatch):
    monkeypatch.setenv("PK_DB_PROVIDER", "turso")
    assert DBManager.publishAtExit(retries=1, delay=0) == 0


def test_publish_drains_as_writer_closes_and_reports_success():
    created = []
    with patch.object(dbm, "DBManager", _fake_db_class([{"dirty": False}], created)):
        assert DBManager.publishAtExit(retries=3, delay=0) == 0
    assert len(created) == 1 and created[0].drained and created[0].closed


def test_non_writer_flushes_its_queue_instead_of_draining():
    created = []
    with patch.object(dbm, "DBManager", _fake_db_class([{"dirty": False, "writer": False}], created)):
        assert DBManager.publishAtExit(retries=1, delay=0) == 0
    assert not created[0].drained
    created[0].writeQueue.flush.assert_called_once()


def test_publish_retries_then_fails_loudly_when_changes_stay_unpublished():
    created = []
    with patch.object(dbm, "DBManager", _fake_db_class([{"dirty": True}], created)):
        assert DBManager.publishAtExit(retries=3, delay=0) == 1
    assert len(created) == 3  # every attempt re-restored and retried


def test_publish_recovers_when_a_later_attempt_succeeds():
    created = []
    with patch.object(dbm, "DBManager", _fake_db_class([RuntimeError("race"), {"dirty": False}], created)):
        assert DBManager.publishAtExit(retries=3, delay=0) == 0
    assert len(created) == 2


def test_shutdown_hooks_cover_sigterm_and_sigint_and_flush_the_queue_first(tmp_path):
    order = []
    sync = SqliteGitHubSync.__new__(SqliteGitHubSync)
    sync._hooked = False
    sync._dirty = False
    sync._timer = None
    sync._lock = __import__("threading").RLock()
    sync.flush = lambda: order.append("db")
    saved = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        for s in saved:  # neutral previous handlers so the chained call is observable and harmless
            signal.signal(s, lambda *a: order.append("prev"))
        with patch("atexit.register") as reg:
            sync.installShutdownHooks(also=(lambda: order.append("queue"),))
        for s in (signal.SIGTERM, signal.SIGINT):
            order.clear()
            signal.getsignal(s)(s, None)
            assert order == ["queue", "db", "prev"]
        order.clear()
        reg.call_args.args[0]()  # the atexit callback does the same, minus the chained handler
        assert order == ["queue", "db"]
    finally:
        for s, h in saved.items():
            signal.signal(s, h)
