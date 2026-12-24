"""
The MIT License (MIT)

Copyright (c) 2023 pkjmesra

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

"""
import atexit
import base64
import hashlib
import json
import os
import signal
import sqlite3
import tempfile
import threading
import zipfile

from PKDevTools.classes.log import default_logger

SQLITE_MAGIC = b"SQLite format 3\x00"
DEFAULT_REPO = "pkjmesra/PKScreener"
DEFAULT_BRANCH = "actions-data-download"
DEFAULT_REMOTE_PATH = "actions-data-download/pkscreener_data.db.zip"
# GitHub refuses files of 100MB or more. The contents API also base64-encodes every upload
# (+33%), so a part stays well below that: a zip at or under this size is one file, a bigger
# one is cut into parts of at most this size.
DEFAULT_MAX_PART_BYTES = 50 * 1024 * 1024
MANIFEST_SUFFIX = ".parts.json"


class SqliteGitHubSync:
    """
    Keeps one SQLite file in step with the ``actions-data-download`` branch of PKScreener.

    Remote layout (``remotePath`` = ``.../pkscreener_data.db.zip``):

    * zip <= ``maxPartBytes``: just ``pkscreener_data.db.zip``;
    * bigger: ``pkscreener_data.db.zip.001``, ``.002`` ... (each <= ``maxPartBytes``) plus
      ``pkscreener_data.db.zip.parts.json`` (part count and SHA-256 of the whole zip) which is
      written last, so a reader never sees a half-uploaded set. The other layout's files are
      removed, so exactly one layout exists after a push.

    * ``download()`` fetches the zip (or all parts, verified against the manifest checksum,
      then recombined), unzips it and swaps it in, only when the local file is missing.
    * ``schedulePush()`` is called after every committed transaction; pushes are debounced.
      ``flush()`` pushes immediately (shutdown). The upload is a consistent snapshot
      (SQLite backup API), zipped, sent with the GitHub contents API - it never touches the
      working copy of any local git checkout.
    * Nothing is pushed without a token, and an unchanged database is never re-uploaded.

    No method raises: sync problems are logged and the local database keeps working.
    """

    def __init__(self, localPath, repo=None, branch=None, remotePath=None, token=None,
                 debounceSeconds=15, session=None, maxPartBytes=None):
        self.localPath = localPath
        self.repo = repo or os.environ.get("PK_SQLITE_REPO", DEFAULT_REPO)
        self.branch = branch or os.environ.get("PK_SQLITE_BRANCH", DEFAULT_BRANCH)
        self.remotePath = remotePath or os.environ.get("PK_SQLITE_REMOTE_PATH", DEFAULT_REMOTE_PATH)
        if maxPartBytes is None:
            try:
                maxPartBytes = int(float(os.environ.get("PK_SQLITE_MAX_PART_MB", "0")) * 1024 * 1024)
            except ValueError:
                maxPartBytes = 0
        self.maxPartBytes = maxPartBytes if maxPartBytes and maxPartBytes > 0 else DEFAULT_MAX_PART_BYTES
        self._token = token
        self.debounceSeconds = debounceSeconds
        self._session = session
        self._lock = threading.RLock()
        self._timer = None
        self._dirty = False
        self._lastDigest = None
        self._hooked = False

    # -- helpers -------------------------------------------------------------------------
    @property
    def session(self):
        if self._session is None:
            import requests
            self._session = requests
        return self._session

    @property
    def token(self):
        if self._token:
            return self._token
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("CI_PAT")
        if not token:
            try:
                from PKDevTools.classes.Environment import PKEnvironment
                token = PKEnvironment().allSecrets.get("GITHUB_TOKEN")
            except Exception:  # pragma: no cover
                token = None
        return token

    def _rawUrl(self, remotePath):
        return f"https://raw.githubusercontent.com/{self.repo}/{self.branch}/{remotePath}"

    def _apiUrl(self, remotePath):
        return f"https://api.github.com/repos/{self.repo}/contents/{remotePath}"

    @property
    def rawUrl(self):
        return self._rawUrl(self.remotePath)

    @property
    def manifestPath(self):
        return f"{self.remotePath}{MANIFEST_SUFFIX}"

    def partPath(self, index):
        return f"{self.remotePath}.{index:03d}"

    def _headers(self):
        return {"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json"}

    @staticmethod
    def _sha256(path):
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for block in iter(lambda: f.read(1024 * 1024), b""):
                h.update(block)
        return h.hexdigest()

    def _snapshotZip(self, workDir):
        """(zipPath, dbDigest): a consistent copy of the database, zipped. Safe while it is written to."""
        snap = os.path.join(workDir, "snapshot.db")
        src = sqlite3.connect(self.localPath)
        dst = sqlite3.connect(snap)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        digest = self._sha256(snap)
        zipPath = os.path.join(workDir, "snapshot.zip")
        with zipfile.ZipFile(zipPath, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
            z.write(snap, os.path.basename(self.localPath))
        os.remove(snap)
        return zipPath, digest

    @staticmethod
    def splitFile(path, maxPartBytes):
        """Cut a file into consecutive parts of at most maxPartBytes; returns the part bytes in order."""
        parts = []
        with open(path, "rb") as f:
            while True:
                block = f.read(maxPartBytes)
                if not block:
                    break
                parts.append(block)
        return parts

    @staticmethod
    def unzipDatabase(zipPath, targetPath):
        """Extract the (single) database member of the zip over targetPath, atomically."""
        with zipfile.ZipFile(zipPath) as z:
            names = [n for n in z.namelist() if not n.endswith("/")]
            if len(names) != 1:
                raise ValueError(f"expected exactly one file in the zip, found {names}")
            tmp = f"{targetPath}.extract"
            with z.open(names[0]) as member, open(tmp, "wb") as out:  # never trust the member's own path
                for block in iter(lambda: member.read(1024 * 1024), b""):
                    out.write(block)
        with open(tmp, "rb") as f:
            if f.read(len(SQLITE_MAGIC)) != SQLITE_MAGIC:
                os.remove(tmp)
                raise ValueError("zip does not contain a SQLite database")
        os.replace(tmp, targetPath)

    # -- download ------------------------------------------------------------------------
    def _fetch(self, remotePath):
        response = self.session.get(self._rawUrl(remotePath), timeout=120)
        return response.content if response.status_code == 200 else None

    def _downloadZip(self, zipPath):
        """Fetch the remote zip (single or multi-part) into zipPath. True if complete and verified."""
        manifestRaw = self._fetch(self.manifestPath)
        if manifestRaw is not None:
            try:
                manifest = json.loads(manifestRaw)
                with open(zipPath, "wb") as out:
                    for i in range(1, int(manifest["parts"]) + 1):
                        data = self._fetch(self.partPath(i))
                        if data is None:
                            raise ValueError(f"part {i} missing")
                        out.write(data)
                if self._sha256(zipPath) == manifest["sha256"]:
                    return True
                default_logger().debug("Recombined SQLite zip failed its checksum; trying the single file")
            except Exception as e:
                default_logger().debug(e, exc_info=True)
        data = self._fetch(self.remotePath)
        if data is None:
            return False
        with open(zipPath, "wb") as out:
            out.write(data)
        return True

    def download(self, force=False):
        """Fetch + unzip the remote database if the local one is missing (or force). True if written."""
        try:
            if os.path.exists(self.localPath) and not force:
                return False
            os.makedirs(os.path.dirname(self.localPath) or ".", exist_ok=True)
            with tempfile.TemporaryDirectory(dir=os.path.dirname(self.localPath) or None) as work:
                zipPath = os.path.join(work, "remote.zip")
                if not self._downloadZip(zipPath):
                    default_logger().debug(f"No remote SQLite zip at {self.rawUrl}")
                    return False
                self.unzipDatabase(zipPath, self.localPath)
            self._lastDigest = self._sha256(self.localPath)
            return True
        except Exception as e:
            default_logger().debug(e, exc_info=True)
            return False

    # -- upload --------------------------------------------------------------------------
    def _existingSha(self, remotePath):
        """sha of a remote file, None if absent; raises if GitHub cannot be read."""
        r = self.session.get(self._apiUrl(remotePath), headers=self._headers(),
                             params={"ref": self.branch}, timeout=60)
        if r.status_code == 200:
            return r.json().get("sha")
        if r.status_code == 404:
            return None
        raise RuntimeError(f"cannot read {remotePath}: {r.status_code}")

    def _putFile(self, remotePath, data, message):
        body = {"message": message, "branch": self.branch,
                "content": base64.b64encode(data).decode("ascii")}
        for _ in range(2):  # one retry if the remote moved between reading sha and writing
            sha = self._existingSha(remotePath)
            if sha:
                body["sha"] = sha
            else:
                body.pop("sha", None)
            r = self.session.put(self._apiUrl(remotePath), headers=self._headers(), json=body, timeout=300)
            if r.status_code in (200, 201):
                return True
            if r.status_code not in (409, 422):
                raise RuntimeError(f"cannot write {remotePath}: {r.status_code}")
        raise RuntimeError(f"conflict writing {remotePath}")

    def _removeStale(self, keep, message):
        """Delete remote files of the other layout / extra parts: anything of ours not in keep."""
        directory, _, base = self.remotePath.rpartition("/")
        r = self.session.get(self._apiUrl(directory), headers=self._headers(),
                             params={"ref": self.branch}, timeout=60)
        if r.status_code != 200:
            return
        for entry in r.json():
            name = entry.get("name", "")
            if (name == base or name.startswith(base + ".")) and entry.get("path") not in keep:
                self.session.delete(self._apiUrl(entry["path"]), headers=self._headers(), timeout=60,
                                    json={"message": message, "sha": entry.get("sha"), "branch": self.branch})

    def push(self, message="Update PKScreener SQLite database"):
        """Upload a zipped snapshot now (split into parts if big). True if GitHub took a new version."""
        with self._lock:
            self._dirty = False
            try:
                if not self.token or not os.path.exists(self.localPath):
                    return False
                with tempfile.TemporaryDirectory(dir=os.path.dirname(self.localPath) or None) as work:
                    zipPath, digest = self._snapshotZip(work)
                    if digest == self._lastDigest:
                        return False
                    if os.path.getsize(zipPath) <= self.maxPartBytes:
                        self._putFile(self.remotePath, open(zipPath, "rb").read(), message)
                        keep = {self.remotePath}
                    else:
                        parts = self.splitFile(zipPath, self.maxPartBytes)
                        keep = {self.manifestPath}
                        for i, data in enumerate(parts, 1):
                            self._putFile(self.partPath(i), data, f"{message} (part {i}/{len(parts)})")
                            keep.add(self.partPath(i))
                        manifest = {"parts": len(parts), "partBytes": self.maxPartBytes,
                                    "sha256": self._sha256(zipPath), "size": os.path.getsize(zipPath)}
                        # Last: readers only switch to the new set once every part is there.
                        self._putFile(self.manifestPath, json.dumps(manifest).encode(), message)
                    self._removeStale(keep, f"{message} (cleanup)")
                self._lastDigest = digest
                return True
            except Exception as e:
                default_logger().debug(e, exc_info=True)
                self._dirty = True
                return False

    def schedulePush(self):
        """A transaction was committed: upload soon (debounced, in the background)."""
        with self._lock:
            self._dirty = True
            if not self.token:
                return
            if self._timer is not None and self._timer.is_alive():
                return
            self._timer = threading.Timer(self.debounceSeconds, self.push)
            self._timer.daemon = True
            self._timer.start()

    def flush(self):
        """Push anything not yet uploaded, right now (startup/shutdown)."""
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            if self._dirty:
                return self.push()
            return False

    def installShutdownHooks(self):
        """Flush on normal interpreter exit and on SIGTERM (bot stop / container shutdown)."""
        if self._hooked:
            return
        self._hooked = True
        atexit.register(self.flush)
        try:
            if threading.current_thread() is threading.main_thread():
                previous = signal.getsignal(signal.SIGTERM)

                def onTerm(signum, frame):
                    self.flush()
                    if callable(previous):
                        previous(signum, frame)
                    else:
                        raise SystemExit(0)

                signal.signal(signal.SIGTERM, onTerm)
        except Exception as e:  # pragma: no cover
            default_logger().debug(e, exc_info=True)
