"""Network-free tests for the own-SQLite provider and its GitHub sync (HTTP is faked)."""
import base64
import hashlib
import io
import json
import os
import sqlite3
import zipfile
from unittest.mock import MagicMock

import pytest

from PKDevTools.classes.DBManager import DBManager
from PKDevTools.classes.SqliteGitHubSync import SQLITE_MAGIC, SqliteGitHubSync


def make_db(path, rows=1, pad=0):
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE t(x)")
    for i in range(rows):
        # incompressible padding so a zip of the db is genuinely large in the split tests
        c.execute("INSERT INTO t VALUES (?)", (os.urandom(pad).hex() if pad else i,))
    c.commit()
    c.close()


class FakeGitHub:
    """Just enough of raw.githubusercontent.com and the contents API, in memory."""

    def __init__(self):
        self.files = {}  # path -> bytes
        self.puts = []
        self.deletes = []

    def get(self, url, headers=None, params=None, timeout=None):
        if "api.github.com" in url:
            path = url.split("/contents/", 1)[1]
            if path in self.files:
                return resp(200, js={"sha": hashlib.sha1(self.files[path]).hexdigest(), "path": path})
            prefix = path.rstrip("/") + "/"
            entries = [{"name": f[len(prefix):], "path": f, "sha": hashlib.sha1(b).hexdigest()}
                       for f, b in self.files.items() if f.startswith(prefix) and "/" not in f[len(prefix):]]
            return resp(200, js=entries) if entries else resp(404)
        path = url.split("/actions-data-download/", 1)[1]
        return resp(200, self.files[path]) if path in self.files else resp(404)

    def put(self, url, headers=None, json=None, timeout=None):
        path = url.split("/contents/", 1)[1]
        self.files[path] = base64.b64decode(json["content"])
        self.puts.append((path, len(self.files[path])))
        return resp(200)

    def delete(self, url, headers=None, json=None, timeout=None):
        path = url.split("/contents/", 1)[1]
        self.files.pop(path, None)
        self.deletes.append(path)
        return resp(200)


REMOTE = "actions-data-download/pkscreener_data.db.zip"


def resp(status, content=b"", js=None):
    r = MagicMock()
    r.status_code = status
    r.content = content
    r.json.return_value = js if js is not None else {}
    return r


@pytest.fixture(autouse=True)
def _legacy_plaintext_env(monkeypatch):
    # Legacy plaintext-zip tests: opt in explicitly; encrypted-mode tests set their own env.
    monkeypatch.delenv("PK_BACKUP_KEY", raising=False)
    monkeypatch.delenv("PK_SQLITE_WRITER", raising=False)
    monkeypatch.setenv("PK_SQLITE_ALLOW_PLAINTEXT", "1")


@pytest.fixture
def path(tmp_path):
    return str(tmp_path / "pk.db")


def count_rows(p):
    c = sqlite3.connect(p)
    try:
        return c.execute("SELECT count(*) FROM t").fetchone()[0]
    finally:
        c.close()


def test_push_uploads_a_zip_not_the_raw_db(path):
    make_db(path, rows=50)
    gh = FakeGitHub()
    assert SqliteGitHubSync(path, token="t", session=gh).push() is True
    assert list(gh.files) == [REMOTE]
    blob = gh.files[REMOTE]
    assert blob.startswith(b"PK") and not blob.startswith(SQLITE_MAGIC)
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        assert z.namelist() == ["pk.db"]


def test_download_unzips_and_roundtrips(path, tmp_path):
    make_db(path, rows=7)
    gh = FakeGitHub()
    SqliteGitHubSync(path, token="t", session=gh).push()
    other = str(tmp_path / "other" / "pk.db")
    assert SqliteGitHubSync(other, token="t", session=gh).download() is True
    assert count_rows(other) == 7
    assert SqliteGitHubSync(other, token="t", session=gh).download() is False  # local file wins


def test_unchanged_db_is_not_reuploaded_and_changes_are(path):
    make_db(path)
    gh = FakeGitHub()
    sync = SqliteGitHubSync(path, token="t", session=gh)
    assert sync.push() is True and sync.push() is False and len(gh.puts) == 1
    c = sqlite3.connect(path); c.execute("INSERT INTO t VALUES (99)"); c.commit(); c.close()
    assert sync.push() is True and len(gh.puts) == 2


def test_big_zip_is_split_into_parts_under_the_limit_and_recombined(path, tmp_path):
    make_db(path, rows=40, pad=4000)  # ~320KB of random hex -> zip well above the tiny test limit
    gh = FakeGitHub()
    limit = 50_000
    assert SqliteGitHubSync(path, token="t", session=gh, maxPartBytes=limit).push() is True
    names = sorted(gh.files)
    assert REMOTE not in names
    assert f"{REMOTE}.parts.json" in names and f"{REMOTE}.001" in names and f"{REMOTE}.002" in names
    assert all(len(b) <= limit for n, b in gh.files.items() if n != f"{REMOTE}.parts.json")
    assert gh.puts[-1][0].endswith(".parts.json")  # manifest is written last
    other = str(tmp_path / "o" / "pk.db")
    assert SqliteGitHubSync(other, token="t", session=gh).download() is True
    assert count_rows(other) == 40


def test_switching_layout_removes_the_other_one(path):
    make_db(path, rows=40, pad=4000)
    gh = FakeGitHub()
    SqliteGitHubSync(path, token="t", session=gh, maxPartBytes=50_000).push()  # parts
    c = sqlite3.connect(path); c.execute("DELETE FROM t"); c.commit(); c.execute("VACUUM"); c.close()
    SqliteGitHubSync(path, token="t", session=gh).push()  # small now -> single zip
    assert list(gh.files) == [REMOTE]
    assert any(".001" in d for d in gh.deletes) and any(d.endswith(".parts.json") for d in gh.deletes)


def test_fewer_parts_after_shrinking_drops_the_extra_parts(path):
    make_db(path, rows=40, pad=4000)
    gh = FakeGitHub()
    sync = SqliteGitHubSync(path, token="t", session=gh, maxPartBytes=50_000)
    sync.push()
    before = len([n for n in gh.files if ".0" in n])
    c = sqlite3.connect(path); c.execute("DELETE FROM t WHERE rowid > 20"); c.commit(); c.execute("VACUUM"); c.close()
    sync.push()
    assert len([n for n in gh.files if ".0" in n]) < before


def test_corrupt_part_is_rejected_by_checksum(path, tmp_path):
    make_db(path, rows=40, pad=4000)
    gh = FakeGitHub()
    SqliteGitHubSync(path, token="t", session=gh, maxPartBytes=50_000).push()
    gh.files[f"{REMOTE}.001"] = b"x" + gh.files[f"{REMOTE}.001"][1:]
    other = str(tmp_path / "o" / "pk.db")
    assert SqliteGitHubSync(other, token="t", session=gh).download() is False
    assert not os.path.exists(other)


def test_download_rejects_missing_or_bogus_remote(path):
    gh = FakeGitHub()
    assert SqliteGitHubSync(path, token="t", session=gh).download() is False
    gh.files[REMOTE] = b"<html>not a zip</html>"
    assert SqliteGitHubSync(path, token="t", session=gh).download() is False
    assert not os.path.exists(path)


def test_zip_without_a_database_is_rejected(path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("evil.txt", "hello")
    gh = FakeGitHub()
    gh.files[REMOTE] = buf.getvalue()
    assert SqliteGitHubSync(path, token="t", session=gh).download() is False
    assert not os.path.exists(path)


def test_push_without_token_does_nothing(path, monkeypatch):
    make_db(path)
    gh = FakeGitHub()
    sync = SqliteGitHubSync(path, session=gh)
    monkeypatch.setattr(SqliteGitHubSync, "token", property(lambda self: None))
    assert sync.push() is False and sync.schedulePush() is None
    assert gh.puts == []


def test_push_failure_never_raises_and_is_retried_at_next_flush(path):
    make_db(path)
    http = MagicMock()
    http.get.side_effect = RuntimeError("network down")
    sync = SqliteGitHubSync(path, token="t", session=http)
    assert sync.push() is False and sync._dirty is True


def test_schedule_is_debounced_and_flush_pushes_immediately(path):
    make_db(path)
    gh = FakeGitHub()
    sync = SqliteGitHubSync(path, token="t", session=gh, debounceSeconds=3600)
    for _ in range(5):
        sync.schedulePush()
    assert gh.puts == []  # waiting for the debounce
    assert sync.flush() is True and len(gh.puts) == 1
    assert sync.flush() is False  # nothing dirty any more


def test_max_part_size_can_be_set_from_the_environment(path, monkeypatch):
    monkeypatch.setenv("PK_SQLITE_MAX_PART_MB", "1")
    assert SqliteGitHubSync(path, token="t").maxPartBytes == 1024 * 1024
    monkeypatch.setenv("PK_SQLITE_MAX_PART_MB", "junk")
    assert SqliteGitHubSync(path, token="t").maxPartBytes == 50 * 1024 * 1024


# ---------- DBManager on its own SQLite ----------

@pytest.fixture
def own_db(path, monkeypatch):
    monkeypatch.setenv("PK_DB_PROVIDER", "sqlite")
    monkeypatch.setenv("PK_SQLITE_PATH", path)
    DBManager._schemaReadyFor.clear()
    monkeypatch.setattr(SqliteGitHubSync, "download", lambda self, force=False: False)
    monkeypatch.setattr(SqliteGitHubSync, "installShutdownHooks", lambda self: None)
    pushes = []
    monkeypatch.setattr(SqliteGitHubSync, "schedulePush", lambda self: pushes.append(1))
    mgr = DBManager()
    yield mgr, pushes
    mgr.close()
    DBManager._schemaReadyFor.clear()


def test_provider_selection(monkeypatch):
    monkeypatch.delenv("PK_DB_PROVIDER", raising=False)
    assert DBManager.provider() == "turso"
    monkeypatch.setenv("PK_DB_PROVIDER", " SQLite ")
    assert DBManager.provider() == "sqlite"
    monkeypatch.setenv("PK_DB_PROVIDER", "mysql")
    assert DBManager.provider() == "turso"


def test_own_sqlite_creates_schema_and_queues_push_on_every_commit(own_db, path):
    mgr, pushes = own_db
    assert os.path.exists(path)
    tables = {r[0] for r in mgr.connection().execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"users", "alertsubscriptions", "scannerjobs", "alertssummary"} <= tables
    before = len(pushes)
    mgr.topUpAlertSubscriptionBalance(5, 100)
    assert len(pushes) > before
    assert mgr.alertsForUser(5).balance == 100


def test_own_sqlite_full_subscription_flow_and_restart(own_db, path, monkeypatch):
    mgr, pushes = own_db
    mgr.topUpAlertSubscriptionBalance(5, 1000)
    n = len(pushes)
    status, bal = mgr.subscribeToScan(5, "X_12_23", 465, "ALL_1M")
    assert (status, bal) == ("SUBSCRIBED", 535) and len(pushes) > n  # transactional commit also queues a push
    mgr.resetScannerJobs()
    mgr.close()
    again = DBManager()  # a restart: same file
    try:
        assert "ALL" in again.alertsForUser(5).scannerJobs  # monthly package survived reset + restart
    finally:
        again.close()


# --------------------------- encrypted, single-writer, generation-checked mode ---------------------------
ENC = "actions-data-download/pkscreener_data.db.enc"
MAN = "actions-data-download/pkscreener_data.manifest.json"


class FakeGitHubRaw(FakeGitHub):
    """Adds the 'raw' Accept behaviour of the contents API used to read the manifest."""

    def get(self, url, headers=None, params=None, timeout=None):
        if "api.github.com" in url and headers and "raw" in headers.get("Accept", ""):
            path = url.split("/contents/", 1)[1]
            return resp(200, self.files[path]) if path in self.files else resp(404)
        return super().get(url, headers=headers, params=params, timeout=timeout)


@pytest.fixture
def enc_env(monkeypatch):
    from PKDevTools.classes.PKDataCrypto import PKDataCrypto
    key = PKDataCrypto.generateDEK()
    monkeypatch.setenv("PK_BACKUP_KEY", key)
    monkeypatch.setenv("PK_SQLITE_WRITER", "1")
    monkeypatch.delenv("PK_SQLITE_ALLOW_PLAINTEXT", raising=False)
    return key


def test_encrypted_push_has_no_plaintext_and_bumps_generation(path, enc_env):
    make_db(path, rows=20)
    gh = FakeGitHubRaw()
    sync = SqliteGitHubSync(path, token="t", session=gh)
    assert sync.push() is True
    assert ENC in gh.files and MAN in gh.files
    assert not gh.files[ENC].startswith(SQLITE_MAGIC) and not any(k.endswith(".zip") for k in gh.files)
    assert json.loads(gh.files[MAN])["seq"] == 1
    # second change => generation 2
    c = sqlite3.connect(path); c.execute("INSERT INTO t VALUES (999)"); c.commit(); c.close()
    assert sync.push() is True
    assert json.loads(gh.files[MAN])["seq"] == 2


def test_encrypted_download_restores_exact_database(path, tmp_path, enc_env):
    make_db(path, rows=7)
    gh = FakeGitHubRaw()
    SqliteGitHubSync(path, token="t", session=gh).push()
    other = str(tmp_path / "replica.db")
    assert SqliteGitHubSync(other, session=gh).download() is True
    assert count_rows(other) == 7


def test_stale_writer_is_refused_and_remote_not_overwritten(path, tmp_path, enc_env):
    make_db(path, rows=3)
    gh = FakeGitHubRaw()
    SqliteGitHubSync(path, token="t", session=gh).push()  # gen 1 by writer A
    other = str(tmp_path / "b.db")
    b = SqliteGitHubSync(other, token="t", session=gh)
    b.download()                                           # writer B based on gen 1
    # A publishes gen 2
    c = sqlite3.connect(path); c.execute("INSERT INTO t VALUES (1)"); c.commit(); c.close()
    SqliteGitHubSync(path, token="t", session=gh).push()
    before = gh.files[ENC]
    # B (stale) changes locally and tries to push
    c = sqlite3.connect(other); c.execute("INSERT INTO t VALUES (2)"); c.commit(); c.close()
    assert b.push() is False and b.conflict is True
    assert gh.files[ENC] == before and json.loads(gh.files[MAN])["seq"] == 2


def test_non_writer_never_pushes_and_wrong_key_does_not_restore(path, tmp_path, enc_env, monkeypatch):
    make_db(path, rows=2)
    gh = FakeGitHubRaw()
    SqliteGitHubSync(path, token="t", session=gh).push()
    monkeypatch.setenv("PK_SQLITE_WRITER", "0")
    c = sqlite3.connect(path); c.execute("INSERT INTO t VALUES (5)"); c.commit(); c.close()
    s = SqliteGitHubSync(path, token="t", session=gh)
    s.schedulePush()
    assert s._timer is None and s.push() is False
    from PKDevTools.classes.PKDataCrypto import PKDataCrypto
    monkeypatch.setenv("PK_BACKUP_KEY", PKDataCrypto.generateDEK())
    assert SqliteGitHubSync(str(tmp_path / "x.db"), session=gh).download() is False
    assert not os.path.exists(str(tmp_path / "x.db"))


def test_plaintext_push_refused_without_explicit_opt_in(path, monkeypatch):
    monkeypatch.delenv("PK_BACKUP_KEY", raising=False)
    monkeypatch.delenv("PK_SQLITE_ALLOW_PLAINTEXT", raising=False)
    make_db(path, rows=2)
    gh = FakeGitHubRaw()
    assert SqliteGitHubSync(path, token="t", session=gh).push() is False
    assert gh.files == {}


def test_encrypted_download_with_token_reads_branch_head_not_the_cdn(path, tmp_path, enc_env):
    make_db(path, rows=4)
    gh = FakeGitHubRaw()
    SqliteGitHubSync(path, token="t", session=gh).push()
    urls = []
    orig = gh.get

    def spy(url, **kw):
        urls.append(url)
        return orig(url, **kw)

    gh.get = spy
    other = str(tmp_path / "r.db")
    assert SqliteGitHubSync(other, token="t", session=gh).download() is True
    assert urls and all("api.github.com" in u for u in urls)
    assert count_rows(other) == 4
