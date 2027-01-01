"""
Encrypted write queue for the GitHub-hosted SQLite database.

Only ONE process (PK_SQLITE_WRITER=1) may publish a new database generation. Every other job must
still be able to "write" (subscription changes, alert summaries ...) without losing data when it
cannot publish. So, in a non-writer process:

* every *committed* INSERT/UPDATE/DELETE/REPLACE is captured (sqlite trace callback, with bound
  parameters expanded) and also applied to the job's local copy, so the job sees its own writes;
* the captured statements are uploaded as one small encrypted file
  ``<dir>/queue/<time>-<uuid>.enc`` (AES-256-GCM, PK_BACKUP_KEY). Each job writes its own new
  path, so concurrent jobs never conflict.

The writer ``drain()``s the queue: it applies every not-yet-applied file in timestamp order inside
one transaction (idempotent via the ``_applied_queue`` table), publishes a new generation, and only
then deletes the applied queue files. Statements (not row images) are replayed, so relative
updates such as ``balance = balance - 5`` compose correctly across jobs.

Limits (by design): other jobs see a job's writes only after the next drain+publish (eventual
consistency); pending statements live in memory until flushed (flushed at exit/debounced).
"""
import atexit
import json
import os
import threading
import time
import uuid
import zlib

from PKDevTools.classes.log import default_logger

QUEUE_AAD = b"pkscreener-db-queue:v1"
QUEUE_DIR = "queue"
APPLIED_TABLE = "_applied_queue"
_WRITE_VERBS = ("INSERT", "UPDATE", "DELETE", "REPLACE")


class SqliteWriteQueue:
    def __init__(self, sync, debounceSeconds=15):
        self.sync = sync
        self.debounceSeconds = debounceSeconds
        self._lock = threading.RLock()
        self._pending = []  # committed statements not yet uploaded
        self._txn = []  # statements of the open transaction
        self._inTxn = False
        self._timer = None
        self._hooked = False

    # ---- paths / crypto -------------------------------------------------------------------
    @property
    def queueDir(self):
        base = self.sync._encDir
        return f"{base}/{QUEUE_DIR}" if base else QUEUE_DIR

    def _encrypt(self, ops):
        from PKDevTools.classes.PKDataCrypto import PKDataCrypto
        raw = zlib.compress(json.dumps(ops).encode("utf-8"), 9)
        return PKDataCrypto.encryptBytes(raw, self.sync.backupKey, aad=QUEUE_AAD)

    def _decrypt(self, blob):
        from PKDevTools.classes.PKDataCrypto import PKDataCrypto
        return json.loads(zlib.decompress(PKDataCrypto.decryptBytes(blob, self.sync.backupKey, aad=QUEUE_AAD)))

    # ---- capture (non-writer) ---------------------------------------------------------------
    def attach(self, conn):
        """Start capturing committed write statements on this connection."""
        conn.set_trace_callback(self._trace)
        if not self._hooked:
            self._hooked = True
            atexit.register(self.flush)

    @staticmethod
    def _isWrite(upper):
        return upper.startswith(_WRITE_VERBS) and APPLIED_TABLE.upper() not in upper

    def _trace(self, statement):
        try:
            upper = statement.lstrip().upper()
            with self._lock:
                if upper.startswith("BEGIN"):
                    self._inTxn, self._txn = True, []
                elif upper.startswith(("COMMIT", "END")):
                    self._pending.extend(self._txn)
                    self._txn, self._inTxn = [], False
                    if self._pending:
                        self._schedule()
                elif upper.startswith("ROLLBACK"):
                    self._txn, self._inTxn = [], False
                elif self._isWrite(upper):
                    if self._inTxn:
                        self._txn.append(statement)
                    else:  # autocommit
                        self._pending.append(statement)
                        self._schedule()
        except Exception as e:  # pragma: no cover - never break the caller's transaction
            default_logger().debug(e, exc_info=True)

    def pendingCount(self):
        with self._lock:
            return len(self._pending)

    def _schedule(self):
        if self._timer is not None and self._timer.is_alive():
            return
        self._timer = threading.Timer(self.debounceSeconds, self.flush)
        self._timer.daemon = True
        self._timer.start()

    def flush(self):
        """Upload pending statements as one encrypted queue file. True if something was uploaded."""
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            if not self._pending or not self.sync.token or not self.sync.encrypted:
                return False
            ops = [{"ts": time.time_ns(), "sql": s} for s in self._pending]
            name = f"{time.time_ns():020d}-{uuid.uuid4().hex}.enc"
            try:
                self.sync._putFile(f"{self.queueDir}/{name}", self._encrypt(ops),
                                   f"DB write queue: {len(ops)} statements")
            except Exception as e:
                default_logger().debug(e, exc_info=True)
                return False
            self._pending = []
            return True

    # ---- drain (writer) ---------------------------------------------------------------------
    def _listQueue(self):
        r = self.sync.session.get(self.sync._apiUrl(self.queueDir), headers=self.sync._headers(),
                                  params={"ref": self.sync.branch}, timeout=60)
        if r.status_code == 404:
            return []
        if r.status_code != 200:
            raise RuntimeError(f"cannot list queue: {r.status_code}")
        return sorted((e for e in r.json() if e.get("name", "").endswith(".enc")), key=lambda e: e["name"])

    def drain(self, conn):
        """Apply queued statements (idempotently), then publish and delete the applied files.

        Returns the number of statements applied. Only call from the designated writer.
        """
        if not (self.sync.isWriter() and self.sync.encrypted and self.sync.token):
            return 0
        entries = self._listQueue()
        if not entries:
            return 0
        conn.execute(f"CREATE TABLE IF NOT EXISTS {APPLIED_TABLE}(name TEXT PRIMARY KEY, appliedAt TEXT)")
        conn.commit()
        done = {r[0] for r in conn.execute(f"SELECT name FROM {APPLIED_TABLE}")}
        applied = 0
        fresh = []
        for entry in entries:
            if entry["name"] in done:
                continue
            blob = self.sync._fetchFresh(entry["path"])
            if blob is None:
                continue
            ops = sorted(self._decrypt(blob), key=lambda o: o["ts"])
            try:
                conn.execute("BEGIN")
                for op in ops:
                    conn.execute(op["sql"])
                conn.execute(f"INSERT INTO {APPLIED_TABLE} VALUES (?, datetime('now'))", (entry["name"],))
                conn.commit()
            except Exception as e:
                conn.rollback()
                default_logger().warning(f"Queue file {entry['name']} failed and was skipped: {e}")
                continue
            applied += len(ops)
            fresh.append(entry)
        if applied or fresh:
            self.sync.conflict = False
            published = self.sync.push("Apply DB write queue")
            # push() is False both for "unchanged" and for failure/conflict: only an unchanged,
            # non-conflicting, non-dirty state means the queue content is already published.
            if published or (not self.sync.conflict and not self.sync._dirty):
                self._deleteApplied([e for e in entries if e["name"] in done or e in fresh])
            else:
                default_logger().warning("Queue applied locally but NOT published; queue files kept.")
        return applied

    def _deleteApplied(self, entries):
        for e in entries:
            try:
                self.sync.session.delete(self.sync._apiUrl(e["path"]), headers=self.sync._headers(), timeout=60,
                                         json={"message": "Queue applied", "sha": e.get("sha"),
                                               "branch": self.sync.branch})
            except Exception as ex:  # pragma: no cover
                default_logger().debug(ex, exc_info=True)
