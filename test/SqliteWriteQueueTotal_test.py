"""SqliteWriteQueue.appliedTotal counts statements applied across drain() calls (offline tests)."""
import sqlite3
from unittest.mock import MagicMock

from PKDevTools.classes.SqliteWriteQueue import SqliteWriteQueue


def _writer_queue(entries, opsByName):
    sync = MagicMock()
    sync.isWriter.return_value = True
    sync.encrypted = True
    sync.token = "t"
    sync.push.return_value = True
    sync.conflict = False
    sync._dirty = False
    sync._fetchFresh.side_effect = lambda path: path  # the "blob" is the path; decoding is stubbed below
    q = SqliteWriteQueue(sync)
    q._listQueue = lambda: entries
    q._decodeOps = lambda blob: opsByName[blob]
    q._deleteApplied = lambda applied: None  # keep entries listed, as if the delete had not happened
    return q


def test_total_accumulates_and_a_repeat_drain_adds_nothing():
    entries = [{"name": "a", "path": "a"}, {"name": "b", "path": "b"}]
    ops = {
        "a": [{"ts": 1, "sql": "CREATE TABLE t(x)"}, {"ts": 2, "sql": "INSERT INTO t VALUES (1)"}],
        "b": [{"ts": 3, "sql": "INSERT INTO t VALUES (2)"}],
    }
    q = _writer_queue(entries, ops)
    conn = sqlite3.connect(":memory:")
    assert q.appliedTotal == 0
    assert q.drain(conn) == 3  # startup drain applies both files
    assert q.appliedTotal == 3
    assert q.drain(conn) == 0  # a later drain finds them already applied
    assert q.appliedTotal == 3
    assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 2


def test_non_writer_drain_is_a_no_op_and_keeps_the_total_at_zero():
    q = _writer_queue([{"name": "a", "path": "a"}], {"a": [{"ts": 1, "sql": "SELECT 1"}]})
    q.sync.isWriter.return_value = False
    assert q.drain(sqlite3.connect(":memory:")) == 0
    assert q.appliedTotal == 0
