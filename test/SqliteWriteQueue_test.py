"""Network-free tests for the encrypted write queue (GitHub is faked in memory)."""
import json
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PKDevTools.classes.PKDataCrypto import PKDataCrypto
from PKDevTools.classes.SqliteGitHubSync import SqliteGitHubSync
from PKDevTools.classes.SqliteWriteQueue import SqliteWriteQueue, QUEUE_DIR
from SqliteGitHubSync_test import FakeGitHubRaw, make_db  # reuse the in-memory GitHub fake

QDIR = f"actions-data-download/{QUEUE_DIR}"
QUEUE_AAD_TEST = b"pkscreener-db-queue:v1"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("PK_BACKUP_KEY", PKDataCrypto.generateDEK())
    monkeypatch.delenv("PK_SQLITE_ALLOW_PLAINTEXT", raising=False)
    monkeypatch.setenv("PK_SQLITE_WRITER", "0")


def open_db(path):
    c = sqlite3.connect(path, check_same_thread=False)
    return c


def seed_writer(tmp_path, gh, monkeypatch):
    """Writer publishes generation 1 of a db with a users table."""
    p = str(tmp_path / "writer.db")
    c = open_db(p)
    c.execute("CREATE TABLE users(id INTEGER PRIMARY KEY, name TEXT, balance REAL)")
    c.execute("INSERT INTO users VALUES (1,'a',100)")
    c.commit(); c.close()
    monkeypatch.setenv("PK_SQLITE_WRITER", "1")
    assert SqliteGitHubSync(p, token="t", session=gh).push() is True
    monkeypatch.setenv("PK_SQLITE_WRITER", "0")
    return p


def replica(tmp_path, name, gh):
    p = str(tmp_path / name)
    sync = SqliteGitHubSync(p, token="t", session=gh)
    assert sync.download() is True
    conn = open_db(p)
    q = SqliteWriteQueue(sync, debounceSeconds=3600)
    q.attach(conn)
    return conn, q


def test_capture_commits_only_and_ignores_reads_ddl_and_rollbacks(tmp_path):
    p = str(tmp_path / "x.db")
    conn = open_db(p)
    sync = SqliteGitHubSync(p, token="t", session=FakeGitHubRaw())
    q = SqliteWriteQueue(sync, debounceSeconds=3600)
    q.attach(conn)
    conn.execute("CREATE TABLE t(a)"); conn.commit()
    conn.execute("INSERT INTO t VALUES (1)"); conn.commit()
    conn.execute("INSERT INTO t VALUES (2)"); conn.rollback()
    conn.execute("SELECT * FROM t").fetchall()
    conn.execute("UPDATE t SET a = 10 WHERE a = 1"); conn.commit()
    assert q.pendingCount() == 2  # INSERT 1 and UPDATE; not the rolled back INSERT, not DDL/SELECT


def test_flush_uploads_encrypted_file_without_plaintext_sql(tmp_path, monkeypatch):
    gh = FakeGitHubRaw()
    seed_writer(tmp_path, gh, monkeypatch)
    conn, q = replica(tmp_path, "r1.db", gh)
    conn.execute("UPDATE users SET name='SECRET-NAME' WHERE id=1"); conn.commit()
    assert q.flush() is True and q.pendingCount() == 0
    files = [k for k in gh.files if k.startswith(QDIR + "/")]
    assert len(files) == 1 and b"SECRET-NAME" not in gh.files[files[0]]


def test_two_jobs_queue_and_writer_applies_everything_once(tmp_path, monkeypatch):
    gh = FakeGitHubRaw()
    seed_writer(tmp_path, gh, monkeypatch)
    c1, q1 = replica(tmp_path, "j1.db", gh)
    c2, q2 = replica(tmp_path, "j2.db", gh)
    c1.execute("INSERT INTO users VALUES (2,'b',0)"); c1.commit()
    c1.execute("UPDATE users SET balance = balance - 30 WHERE id=1"); c1.commit()
    c2.execute("UPDATE users SET balance = balance - 5 WHERE id=1"); c2.commit()
    c2.execute("INSERT INTO users VALUES (3,'c',0)"); c2.commit()
    assert q1.flush() and q2.flush()
    # each job sees its own writes locally
    assert c1.execute("SELECT balance FROM users WHERE id=1").fetchone()[0] == 70

    monkeypatch.setenv("PK_SQLITE_WRITER", "1")
    wpath = str(tmp_path / "w2.db")
    wsync = SqliteGitHubSync(wpath, token="t", session=gh)
    wsync.download()
    wconn = open_db(wpath)
    wq = SqliteWriteQueue(wsync)
    assert wq.drain(wconn) == 4
    # relative updates compose across jobs: 100 - 30 - 5
    assert wconn.execute("SELECT balance FROM users WHERE id=1").fetchone()[0] == 65
    assert wconn.execute("SELECT count(*) FROM users").fetchone()[0] == 3
    assert [k for k in gh.files if k.startswith(QDIR + "/")] == []  # deleted after publishing
    assert json.loads(gh.files["actions-data-download/pkscreener_data.manifest.json"])["seq"] == 2

    # a fresh reader now gets all the changes
    r = str(tmp_path / "fresh.db")
    monkeypatch.setenv("PK_SQLITE_WRITER", "0")
    SqliteGitHubSync(r, token="t", session=gh).download()
    assert sqlite3.connect(r).execute("SELECT count(*) FROM users").fetchone()[0] == 3


def test_drain_is_idempotent_if_files_were_not_deleted(tmp_path, monkeypatch):
    gh = FakeGitHubRaw()
    seed_writer(tmp_path, gh, monkeypatch)
    c1, q1 = replica(tmp_path, "j1.db", gh)
    c1.execute("UPDATE users SET balance = balance - 10 WHERE id=1"); c1.commit()
    q1.flush()
    monkeypatch.setenv("PK_SQLITE_WRITER", "1")
    wpath = str(tmp_path / "w.db")
    wsync = SqliteGitHubSync(wpath, token="t", session=gh)
    wsync.download()
    wconn = open_db(wpath)
    wq = SqliteWriteQueue(wsync)
    gh.delete = lambda *a, **k: None  # simulate crash before deleting queue files
    assert wq.drain(wconn) == 1
    assert wq.drain(wconn) == 0  # already applied: not applied twice
    assert wconn.execute("SELECT balance FROM users WHERE id=1").fetchone()[0] == 90


def test_non_writer_never_drains_and_failed_publish_keeps_queue(tmp_path, monkeypatch):
    gh = FakeGitHubRaw()
    seed_writer(tmp_path, gh, monkeypatch)
    c1, q1 = replica(tmp_path, "j1.db", gh)
    c1.execute("UPDATE users SET name='z' WHERE id=1"); c1.commit(); q1.flush()
    wsync = SqliteGitHubSync(str(tmp_path / "n.db"), token="t", session=gh)
    assert SqliteWriteQueue(wsync).drain(open_db(str(tmp_path / "n.db"))) == 0  # not the writer

    monkeypatch.setenv("PK_SQLITE_WRITER", "1")
    wpath = str(tmp_path / "w.db")
    ws = SqliteGitHubSync(wpath, token="t", session=gh)
    ws.download()
    wconn = open_db(wpath)
    gh.put = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("github down"))
    SqliteWriteQueue(ws).drain(wconn)
    assert [k for k in gh.files if k.startswith(QDIR + "/")]  # kept: the publish failed


def test_bad_statement_is_skipped_without_breaking_other_files(tmp_path, monkeypatch):
    gh = FakeGitHubRaw()
    seed_writer(tmp_path, gh, monkeypatch)
    c1, q1 = replica(tmp_path, "j1.db", gh)
    q1._pending.append("INSERT INTO no_such_table VALUES (1)"); q1.flush()
    c2, q2 = replica(tmp_path, "j2.db", gh)
    c2.execute("UPDATE users SET name='ok' WHERE id=1"); c2.commit(); q2.flush()
    monkeypatch.setenv("PK_SQLITE_WRITER", "1")
    wpath = str(tmp_path / "w.db")
    ws = SqliteGitHubSync(wpath, token="t", session=gh)
    ws.download()
    wconn = open_db(wpath)
    assert SqliteWriteQueue(ws).drain(wconn) == 1
    assert wconn.execute("SELECT name FROM users WHERE id=1").fetchone()[0] == "ok"


def test_writer_quarantines_malformed_files_and_applies_the_good_one(tmp_path, monkeypatch):
    """A corrupt queue file (the PKENC-less / truncated kind seen on the live branch) must not block the writer."""
    gh = FakeGitHubRaw()
    seed_writer(tmp_path, gh, monkeypatch)
    c1, q1 = replica(tmp_path, "j1.db", gh)
    c1.execute("UPDATE users SET name='ok' WHERE id=1"); c1.commit(); q1.flush()
    # names sort BEFORE the good file, so the old code would have failed on them first
    gh.files[f"{QDIR}/00000000000000000001-nomagic.enc"] = b"\xe5\x81\x8b" * 60
    gh.files[f"{QDIR}/00000000000000000002-trunc.enc"] = b"PKENC\x01>"
    monkeypatch.setenv("PK_SQLITE_WRITER", "1")
    wpath = str(tmp_path / "w.db")
    ws = SqliteGitHubSync(wpath, token="t", session=gh)
    ws.download()
    wconn = open_db(wpath)
    assert SqliteWriteQueue(ws).drain(wconn) == 1
    assert wconn.execute("SELECT name FROM users WHERE id=1").fetchone()[0] == "ok"
    quarantined = sorted(k for k in gh.files if k.startswith("actions-data-download/queue-quarantine/"))
    assert len(quarantined) == 2
    assert not [k for k in gh.files if k.startswith(QDIR + "/")]  # all three removed from the queue


def test_wrong_key_file_is_left_in_queue_not_quarantined(tmp_path, monkeypatch):
    gh = FakeGitHubRaw()
    seed_writer(tmp_path, gh, monkeypatch)
    foreign = PKDataCrypto.encryptBytes(b"x", PKDataCrypto.generateDEK(), aad=QUEUE_AAD_TEST)
    gh.files[f"{QDIR}/00000000000000000001-other-key.enc"] = foreign
    monkeypatch.setenv("PK_SQLITE_WRITER", "1")
    wpath = str(tmp_path / "w.db")
    ws = SqliteGitHubSync(wpath, token="t", session=gh)
    ws.download()
    assert SqliteWriteQueue(ws).drain(open_db(wpath)) == 0
    assert f"{QDIR}/00000000000000000001-other-key.enc" in gh.files  # kept for a correct key
    assert not [k for k in gh.files if k.startswith("actions-data-download/queue-quarantine/")]


def test_flush_refuses_to_upload_a_blob_that_does_not_round_trip(tmp_path, monkeypatch):
    gh = FakeGitHubRaw()
    seed_writer(tmp_path, gh, monkeypatch)
    conn, q = replica(tmp_path, "r.db", gh)
    q._pending.append("UPDATE users SET name='x' WHERE id=1")
    monkeypatch.setattr(q, "_encrypt", lambda ops: b"PKENC\x01" + b"\x00" * 40)  # corrupt output
    assert q.flush() is False
    assert q.pendingCount() == 1  # kept in memory, not lost
    assert not [k for k in gh.files if k.startswith(QDIR + "/")]


def test_flush_discards_upload_that_does_not_read_back_identically(tmp_path, monkeypatch):
    gh = FakeGitHubRaw()
    seed_writer(tmp_path, gh, monkeypatch)
    conn, q = replica(tmp_path, "r.db", gh)
    conn.execute("UPDATE users SET name='y' WHERE id=1"); conn.commit()
    real_put = gh.put

    def corrupting_put(url, headers=None, json=None, timeout=None):
        out = real_put(url, headers=headers, json=json, timeout=timeout)
        path = url.split("/contents/", 1)[1]
        gh.files[path] = gh.files[path][:-1] + bytes([gh.files[path][-1] ^ 1])  # GitHub stores altered bytes
        return out

    gh.put = corrupting_put
    assert q.flush() is False
    assert q.pendingCount() == 1
    assert not [k for k in gh.files if k.startswith(QDIR + "/")]  # the unverifiable upload was removed
