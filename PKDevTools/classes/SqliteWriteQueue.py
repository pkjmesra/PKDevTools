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
QUARANTINE_DIR = "queue-quarantine"
APPLIED_TABLE = "_applied_queue"
_WRITE_VERBS = ("INSERT", "UPDATE", "DELETE", "REPLACE")


class MalformedQueueFile(Exception):
    """A queue file that can never be valid under any key (no PKENC header, truncated, or not a
    list of write statements after a successful authenticated decrypt). Safe to quarantine."""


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
        self.appliedTotal = 0  # statements applied by drain() over this object's lifetime

    # ---- paths / crypto -------------------------------------------------------------------
    @property
    def queueDir(self):
        base = self.sync._encDir
        return f"{base}/{QUEUE_DIR}" if base else QUEUE_DIR

    def _encrypt(self, ops):
        from PKDevTools.classes.PKDataCrypto import PKDataCrypto
        raw = zlib.compress(json.dumps(ops).encode("utf-8"), 9)
        return PKDataCrypto.encryptBytes(raw, self.sync.backupKey, aad=QUEUE_AAD)

    @property
    def quarantineDir(self):
        base = self.sync._encDir
        return f"{base}/{QUARANTINE_DIR}" if base else QUARANTINE_DIR

    def _decodeOps(self, blob):
        """Decrypt and validate one queue file, returning its statements sorted by ``ts``.

        Raises MalformedQueueFile when the bytes can never be a valid queue file, and ValueError when
        authenticated decryption fails (wrong/rotated key or altered bytes: it is NOT proven malformed,
        so such a file must never be moved out of the queue).
        """
        from PKDevTools.classes.PKDataCrypto import MAGIC, NONCE_LEN, PKDataCrypto
        if not PKDataCrypto.isEncryptedPayload(blob) or len(blob) <= len(MAGIC) + 1 + NONCE_LEN + 16:
            raise MalformedQueueFile("missing PKENC header or truncated payload")
        raw = PKDataCrypto.decryptBytes(blob, self.sync.backupKey, aad=QUEUE_AAD)  # ValueError: key/auth
        try:
            ops = json.loads(zlib.decompress(raw))
        except Exception as e:
            raise MalformedQueueFile(f"payload is not compressed JSON: {e}") from e
        if not isinstance(ops, list) or not ops:
            raise MalformedQueueFile("queue file holds no statements")
        for op in ops:
            if not (isinstance(op, dict) and isinstance(op.get("ts"), int) and isinstance(op.get("sql"), str)
                    and op["sql"].lstrip().upper().startswith(_WRITE_VERBS)):
                raise MalformedQueueFile("queue file holds a statement that is not a write")
        return sorted(ops, key=lambda o: o["ts"])

    def _discard(self, path):
        """Delete a remote file we just wrote but could not verify."""
        sha = self.sync._existingSha(path)
        if sha:
            self.sync.session.delete(self.sync._apiUrl(path), headers=self.sync._headers(), timeout=60,
                                     json={"message": "Discard unverifiable DB write queue file",
                                           "sha": sha, "branch": self.sync.branch})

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
            path = f"{self.queueDir}/{name}"
            blob = self._encrypt(ops)
            try:
                # 1. Sanity check BEFORE upload: the blob must decrypt with this key and hold exactly
                #    the statements we meant to queue. Otherwise nothing is uploaded and the statements
                #    stay pending in memory, so a bad file can never reach the writer.
                if self._decodeOps(blob) != sorted(ops, key=lambda o: o["ts"]):
                    raise MalformedQueueFile("round trip changed the queued statements")
                # 2. Upload, then read the file back from GitHub and require identical bytes, so a
                #    file that GitHub stored differently is removed rather than left for the writer.
                self.sync._putFile(path, blob, f"DB write queue: {len(ops)} statements")
                if self.sync._fetchFresh(path) != blob:
                    self._discard(path)
                    raise MalformedQueueFile("uploaded queue file does not read back identically")
            except Exception as e:
                default_logger().warning(f"DB write queue: {len(ops)} statements NOT queued, kept in memory: {e}")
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
            malformed = None
            try:
                ops = self._decodeOps(blob)
            except MalformedQueueFile as e:
                malformed = e
            except ValueError as e:
                # Authentication failed: wrong/rotated key or altered bytes. Never move it (a correct key
                # may still read it); leave it in place, log it, and keep applying the other files.
                default_logger().error(f"Queue file {entry['name']} cannot be decrypted and was left in place: {e}")
                continue
            if malformed is not None:
                # Handled outside the except block so the log shows no chained traceback.
                self._quarantine(entry, blob, malformed)  # can never be applied: move it out of the queue
                continue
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
        self.appliedTotal += applied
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

    def _quarantine(self, entry, blob, reason):
        """Copy an unreadable queue file to the quarantine folder, then remove it from the queue.

        The copy is written first: if that fails, the queue file stays where it is."""
        try:
            self.sync._putFile(f"{self.quarantineDir}/{entry['name']}", blob,
                               "Quarantine malformed DB write queue file")
        except Exception as e:
            default_logger().error(f"Queue file {entry['name']} is malformed ({reason}) and could NOT be "
                                   f"quarantined; left in queue: {e}")
            return
        default_logger().error(f"Queue file {entry['name']} is malformed ({reason}); moved to {QUARANTINE_DIR}/")
        self._deleteApplied([entry])

    def _deleteApplied(self, entries):
        for e in entries:
            try:
                self.sync.session.delete(self.sync._apiUrl(e["path"]), headers=self.sync._headers(), timeout=60,
                                         json={"message": "Queue applied", "sha": e.get("sha"),
                                               "branch": self.sync.branch})
            except Exception as ex:  # pragma: no cover
                default_logger().debug(ex, exc_info=True)
